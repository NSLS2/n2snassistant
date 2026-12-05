"""Calls to the JupyterHub REST API and to the user's own server, always with
the user's OAuth token (user-limited scopes), never with the service's."""

from __future__ import annotations

import json
from urllib.parse import quote

from tornado.httpclient import AsyncHTTPClient, HTTPClientError, HTTPRequest


class HubError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"{status}: {message}")
        self.status = status
        self.message = message


class HubClient:
    def __init__(self, api_url: str, proxy_url: str, server_name: str, validate_cert: bool = True):
        self.api_url = api_url.rstrip("/")
        self.proxy_url = proxy_url.rstrip("/")
        self.server_name = server_name
        self.validate_cert = validate_cert
        self.http = AsyncHTTPClient()

    async def _request(self, url: str, token: str, method: str = "GET", body=None) -> dict | None:
        headers = {"Authorization": f"token {token}", "Accept": "application/json"}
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
            request_timeout=30,
            # A redirect from the user's own server must not make the Hub host
            # fetch somewhere else with the user's token.
            follow_redirects=False,
        )
        try:
            resp = await self.http.fetch(req)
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
        return json.loads(resp.body)

    # -- Hub API ----------------------------------------------------------

    async def user_model(self, name: str, token: str) -> dict:
        return await self._request(f"{self.api_url}/users/{quote(name)}", token)

    async def token_user(self, token: str) -> str:
        """The Hub user a token belongs to (any token the Hub issued to a user:
        the one the user's own server was started with is the caller here)."""
        model = await self._request(f"{self.api_url}/user", token)
        if model.get("kind") != "user":
            raise HubError(403, "not a user token")
        return model["name"]

    def server_started(self, user_model: dict) -> str:
        """The server's start time as the Hub reports it: it changes with every
        new job, and so does everything the server knew (the sign-in)."""
        server = (user_model.get("servers") or {}).get(self.server_name) or {}
        return str(server.get("started") or "")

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

    # -- the user's server -------------------------------------------------

    def server_url(self, name: str, path: str = "") -> str:
        base = f"{self.proxy_url}/user/{quote(name)}/{quote(self.server_name)}"
        return base + path

    async def server_api(self, name: str, token: str, path: str, method="GET", body=None):
        return await self._request(self.server_url(name, path), token, method=method, body=body)
