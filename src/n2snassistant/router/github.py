"""The router's GitHub App client. It is the only place the app's client secret
lives: GitHub needs it to redeem a code and to refresh a user token (PKCE does
not replace it), and a user's job must not hold it. The secret comes from the
N2SNASSISTANT_GITHUB_CLIENT_SECRET environment variable, never from a command
line, and no token or secret is ever logged."""

from __future__ import annotations

import json
import urllib.parse

from tornado.httpclient import AsyncHTTPClient, HTTPClientError, HTTPRequest


class GitHubError(Exception):
    def __init__(self, error: str, description: str = ""):
        super().__init__(error)
        self.error = error
        self.description = description


class GitHubApp:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        url: str = "https://github.com",
        api_url: str = "https://api.github.com",
        validate_cert: bool = True,
    ):
        self.client_id = client_id
        self._secret = client_secret
        self.redirect_uri = redirect_uri
        self.url = url.rstrip("/")
        self.api_url = api_url.rstrip("/")
        self.validate_cert = validate_cert
        self.http = AsyncHTTPClient()

    async def _fetch(self, url: str, method: str, **kwargs):
        headers = {"Accept": "application/json", "User-Agent": "n2snassistant-router"}
        headers.update(kwargs.pop("headers", {}))
        req = HTTPRequest(
            url,
            method=method,
            headers=headers,
            validate_cert=self.validate_cert,
            request_timeout=20,
            follow_redirects=False,
            allow_nonstandard_methods=True,
            **kwargs,
        )
        try:
            return await self.http.fetch(req)
        except HTTPClientError as e:
            if e.code == 599:
                raise GitHubError("unreachable", str(e)) from None
            raise GitHubError(f"http_{e.code}", "GitHub refused the request") from None

    async def _token_request(self, form: dict) -> dict:
        body = urllib.parse.urlencode(
            {"client_id": self.client_id, "client_secret": self._secret, **form}
        )
        resp = await self._fetch(
            f"{self.url}/login/oauth/access_token",
            "POST",
            body=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        data = json.loads(resp.body or b"{}")
        # GitHub answers a refused request with 200 and an error in the body.
        if "error" in data:
            raise GitHubError(data["error"], data.get("error_description", ""))
        if not data.get("access_token") or not data.get("refresh_token"):
            # A token that does not expire would never be refreshed or limited.
            raise GitHubError("no_refresh_token", "the GitHub App must issue expiring user tokens")
        return {
            "access_token": data["access_token"],
            "refresh_token": data["refresh_token"],
            "expires_in": data.get("expires_in", 28800),
        }

    async def login(self, access_token: str) -> str:
        resp = await self._fetch(
            f"{self.api_url}/user",
            "GET",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/vnd.github+json",
            },
        )
        return json.loads(resp.body)["login"]

    async def exchange(self, code: str, verifier: str) -> dict:
        out = await self._token_request(
            {"code": code, "code_verifier": verifier, "redirect_uri": self.redirect_uri}
        )
        out["login"] = await self.login(out["access_token"])
        return out

    async def refresh(self, refresh_token: str) -> dict:
        return await self._token_request(
            {"grant_type": "refresh_token", "refresh_token": refresh_token}
        )

    async def revoke(self, access_token: str) -> None:
        try:
            await self._fetch(
                f"{self.api_url}/applications/{self.client_id}/token",
                "DELETE",
                body=json.dumps({"access_token": access_token}),
                headers={"Content-Type": "application/json"},
                auth_username=self.client_id,
                auth_password=self._secret,
            )
        except GitHubError as e:
            # Already gone is as good as revoked.
            if e.error != "http_404":
                raise
