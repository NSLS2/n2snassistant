"""Calls to the JupyterHub REST API and to the user's own server, always with
the user's OAuth token (user-limited scopes), never with the service's."""

from __future__ import annotations

import json
from urllib.parse import quote, urlsplit

from tornado.httpclient import AsyncHTTPClient, HTTPClientError, HTTPRequest

# Calls that make the user's server talk to Entra or to the router's broker
# (a sign-in redeems a code and then refreshes every other API; a connection
# makes up to three provider calls): longer than the holder's own budget for them
# (server/holder.py), so the router does not give up on a sign-in the holder
# is about to finish.
HOLDER_TIMEOUT = 120
# One call from the holder to the router's broker (server/holder.py CONNECTION_TIMEOUT, which
# a test keeps equal). A logout makes one per connection, one after the other.
BROKER_CALL_TIMEOUT = 95
# The scope the Hub gives the token of a server whose owner may use the assistant
# (Hub configuration: custom_scopes, a role for the people who may, and
# Spawner.server_token_scopes; see the README). The broker accepts no token
# without it: any Hub user has a token that names them, but only these may use
# the secrets the broker holds.
BROKER_SCOPE = "custom:n2snassistant:broker"
# Calls to one user's server in flight at once, and the largest answer read.
SERVER_CALLS_PER_USER = 3
SERVER_MAX_BODY = 1 << 20
# Broker token checks in flight at once. They have a client of their own, so a
# flood of tokens that are not valid cannot take the slots of the Hub calls
# everyone needs.
BROKER_VALIDATIONS = 20


class HubError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"{status}: {message}")
        self.status = status
        self.message = message


class NotPermitted(HubError):
    """A valid Hub user token without the broker scope."""


class HubClient:
    def __init__(self, api_url: str, proxy_url: str, server_name: str, validate_cert: bool = True):
        self.api_url = api_url.rstrip("/")
        self.proxy_url = proxy_url.rstrip("/")
        self.server_name = server_name
        self.validate_cert = validate_cert
        # The Hub's API on Tornado's shared client (JupyterHub's own token
        # checks use it too); a user's own server on a client of its own, so a
        # slow or stalled server cannot take the slots everyone needs.
        self.http = AsyncHTTPClient()
        self.server_http = AsyncHTTPClient(
            force_instance=True, max_clients=200, max_body_size=SERVER_MAX_BODY
        )
        self.broker_http = AsyncHTTPClient(force_instance=True, max_clients=BROKER_VALIDATIONS)
        self.server_calls: dict[tuple[str, bool], int] = {}
        # The host name of each user's server, from the Hub API ("" when the Hub
        # routes by path only); see server_host.
        self.server_hosts: dict[str, str] = {}

    async def _request(
        self,
        url: str,
        token: str,
        method: str = "GET",
        body=None,
        timeout: float = 30,
        http=None,
        host: str = "",
    ) -> dict | None:
        headers = {"Authorization": f"token {token}", "Accept": "application/json"}
        if host:
            headers["Host"] = host
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body)
        elif method in ("POST", "PUT", "PATCH"):
            body = ""
        req = HTTPRequest(
            url,
            method=method,
            headers=headers,
            body=body,
            validate_cert=self.validate_cert,
            request_timeout=timeout,
            # A redirect from the user's own server must not make the Hub host
            # fetch somewhere else with the user's token.
            follow_redirects=False,
            # The Hub's DELETE of a server takes a body ({"remove": true}).
            allow_nonstandard_methods=method == "DELETE" and body is not None,
        )
        try:
            resp = await (http or self.http).fetch(req)
        except OSError as e:  # refused, unreachable, TLS
            raise HubError(502, f"unreachable: {e}") from None
        except HTTPClientError as e:
            if e.code == 599:
                raise HubError(502, f"unreachable: {e}") from None
            detail = e.response.body.decode("utf-8", "replace") if e.response else str(e)
            try:
                detail = json.loads(detail).get("message", detail)
            except (ValueError, AttributeError):
                pass
            raise HubError(e.code, detail) from None
        if not resp.body:
            return None
        try:
            return json.loads(resp.body)
        except ValueError:
            raise HubError(502, "not a JSON answer") from None

    # -- Hub API ----------------------------------------------------------

    async def user_model(self, name: str, token: str, include_stopped: bool = False) -> dict:
        url = f"{self.api_url}/users/{quote(name)}"
        if include_stopped:
            url += "?include_stopped_servers=1"
        model = await self._request(url, token)
        server = self.server_model(model or {})
        if server:
            # With the Hub's subdomain_host the server's url is a full URL on a
            # host name of the user's own; without it, a path.
            self.server_hosts[name] = urlsplit(str(server.get("url") or "")).netloc
        else:
            self.server_hosts.pop(name, None)
        return model

    async def token_user(self, token: str) -> str:
        """The Hub user a token belongs to, when it carries BROKER_SCOPE: the one
        the Hub gave the user's own server is the caller here."""
        model = await self._request(f"{self.api_url}/user", token, http=self.broker_http)
        if model.get("kind") != "user":
            raise HubError(403, "not a user token")
        if BROKER_SCOPE not in model.get("scopes", []):
            raise NotPermitted(403, f"the token lacks the scope {BROKER_SCOPE}")
        return model["name"]

    def server_started(self, user_model: dict) -> str:
        """The server's start time as the Hub reports it: it changes with every
        new job, and so does everything the server knew (the sign-in)."""
        server = (user_model.get("servers") or {}).get(self.server_name) or {}
        return str(server.get("started") or "")

    def server_model(self, user_model: dict) -> dict:
        """The server's entry in the user model, `{}` when the Hub has none."""
        return (user_model.get("servers") or {}).get(self.server_name) or {}

    def server_state(self, user_model: dict) -> str:
        """`running`, `pending:<what>`, or `stopped`."""
        server = (user_model.get("servers") or {}).get(self.server_name)
        if server is None:
            return "stopped"
        if server.get("pending"):
            return "pending:" + str(server["pending"])
        if server.get("ready"):
            return "running"
        return "stopped"

    async def start_server(self, name: str, token: str, options: dict | None = None) -> None:
        url = f"{self.api_url}/users/{quote(name)}/servers/{quote(self.server_name)}"
        try:
            await self._request(url, token, method="POST", body=options or {})
        except HubError as e:
            if e.status == 400 and "already running" in e.message:
                return
            raise

    async def stop_server(self, name: str, token: str, remove: bool = False) -> None:
        """Stop the server (a pending start is cancelled); `remove` also deletes
        the Hub's record of it. A server the Hub does not know is done."""
        url = f"{self.api_url}/users/{quote(name)}/servers/{quote(self.server_name)}"
        try:
            await self._request(
                url, token, method="DELETE", body={"remove": True} if remove else None
            )
        except HubError as e:
            if e.status != 404:
                raise

    # -- the user's server -------------------------------------------------

    def server_url(self, name: str, path: str = "") -> str:
        base = f"{self.proxy_url}/user/{quote(name)}/{quote(self.server_name)}"
        return base + path

    async def server_host(self, name: str, token: str) -> str:
        """The `Host` the Hub proxy routes the user's server by, "" for none.
        The connection still goes to proxy_url (TLS checks the proxy's own
        name), so a wrong value can only miss on the Hub's own proxy: the
        user's token never goes anywhere else."""
        if name not in self.server_hosts:
            await self.user_model(name, token)
        return self.server_hosts.get(name, "")

    async def server_api(
        self,
        name: str,
        token: str,
        path: str,
        method="GET",
        body=None,
        timeout: float = 30,
        limited: bool = True,
    ):
        # A sign-out (limited=False) is counted apart, one at a time: other
        # calls cannot keep it out, and it cannot fill the client either.
        key = (name, limited)
        if self.server_calls.get(key, 0) >= (SERVER_CALLS_PER_USER if limited else 1):
            raise HubError(429, "too many requests to the OpenCode server at once")
        self.server_calls[key] = self.server_calls.get(key, 0) + 1
        try:
            return await self._request(
                self.server_url(name, path),
                token,
                method=method,
                body=body,
                timeout=timeout,
                http=self.server_http,
                host=await self.server_host(name, token),
            )
        finally:
            self.server_calls[key] -= 1
            if not self.server_calls[key]:
                del self.server_calls[key]
