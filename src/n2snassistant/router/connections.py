"""The opt-in connections (GitHub, Slack, Microsoft 365): what every provider shares. A
provider holds its OAuth app's client ID, and its client secret when the
provider needs one (GitHub always does; Slack only if it refuses a refresh
without one). The secret is read from an environment variable by the router
and never leaves it: the token holder in the user's job asks the router for
the three calls that need it (`exchange`, `refresh`, `revoke`). No token or
secret is ever logged."""

from __future__ import annotations

from tornado.httpclient import AsyncHTTPClient, HTTPClientError, HTTPRequest


class ProviderError(Exception):
    def __init__(self, error: str, description: str = ""):
        super().__init__(error)
        self.error = error
        self.description = description


class Provider:
    name = ""
    title = ""
    description = ""
    # HTML shown under the panel's buttons; written by the provider, never from input.
    help = ""
    brokered = True
    login_hint = False

    def __init__(self, validate_cert: bool = True):
        self.validate_cert = validate_cert
        # Not Tornado's shared client: a slow provider must not take the slots
        # the Hub's token checks need.
        self.http = AsyncHTTPClient(force_instance=True, max_clients=50)

    async def _fetch(self, url: str, method: str, timeout: float = 20, **kwargs):
        headers = {"Accept": "application/json", "User-Agent": "n2snassistant-router"}
        headers.update(kwargs.pop("headers", {}))
        req = HTTPRequest(
            url,
            method=method,
            headers=headers,
            validate_cert=self.validate_cert,
            request_timeout=timeout,
            follow_redirects=False,
            allow_nonstandard_methods=True,
            **kwargs,
        )
        try:
            return await self.http.fetch(req)
        except HTTPClientError as e:
            if e.code == 599:
                raise ProviderError("unreachable", str(e)) from None
            if e.code == 429:
                raise ProviderError(
                    "ratelimited", f"{self.title} is rate limiting the router"
                ) from None
            raise ProviderError(
                f"http_{e.code}", f"{self.title} refused the request{self.refusal(e)}"
            ) from None

    def refusal(self, error: HTTPClientError) -> str:
        """What the provider said about a refused request, for the page. Empty unless
        a provider knows a safe part of its answer to show."""
        return ""

    async def exchange(self, code: str, verifier: str) -> dict:
        raise NotImplementedError

    async def refresh(self, refresh_token: str) -> dict:
        raise NotImplementedError

    async def revoke(self, access_token: str) -> None:
        raise NotImplementedError


class EntraConnection:
    """A connection that the token holder completes with Entra itself (a public
    client, no secret): the router only shows it on the page, sends the browser
    to Entra with the person's login hint and takes it back. It has no broker
    endpoints."""

    help = ""
    brokered = False
    login_hint = True

    def __init__(self, name: str, title: str, description: str):
        self.name = name
        self.title = title
        self.description = description
