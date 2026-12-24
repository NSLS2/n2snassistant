"""The router's Atlassian (Jira) OAuth 2.0 (3LO) client. It is the only place the app's
client secret lives: Atlassian needs it to redeem a code and to refresh, and a user's
job must not hold it. The secret comes from the N2SNASSISTANT_JIRA_CLIENT_SECRET
environment variable, never from a command line, and no token or secret is ever logged.

Atlassian documents no PKCE for this flow, but the holder's code challenge is sent in the
authorize URL, so the verifier is sent back: it works whether Atlassian honours it or not.
Refresh tokens rotate (every refresh returns the next one; the old one stops working), which
needs the `offline_access` scope. A refresh Atlassian refuses (403 `invalid_grant`: the
token expired after 90 days of inactivity, the password changed, or it was already
used) ends the connection. Atlassian documents no revoke call for these tokens, so
Disconnect only forgets them; the grant is removed in the person's Atlassian account.

The Atlassian Government Cloud uses other addresses than the commercial cloud
(auth.atlassian-us-gov-mod.com and api.atlassian-us-gov-mod.com), so both are settings."""

from __future__ import annotations

import json
import urllib.parse

from .connections import Provider, ProviderError

# What Atlassian answers when a refresh token is no longer usable (403 invalid_grant).
# A 400 or 401 is the app's own fault (a wrong or rotated client secret): it keeps the
# connection, which works again once the router is configured right.
DEAD_REFRESH = "http_403"


class JiraApp(Provider):
    name = "jira"
    title = "Jira"
    description = (
        "Read and change issues you can see in NSLS-II Jira, through the NSLS-II Assistant "
        "Atlassian app."
    )
    # Shown connected or not: this is the one connection that can change data.
    help = (
        "<p><strong>This connection has both read and write access to Jira:</strong> "
        "the assistant can create issues, comment and move issues, as you, wherever your own "
        "Jira permissions allow. Disconnect here, and remove the grant in your Atlassian "
        "account, to take that away.</p>"
    )

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        auth_url: str = "https://auth.atlassian.com",
        api_url: str = "https://api.atlassian.com",
        validate_cert: bool = True,
    ):
        super().__init__(validate_cert)
        self.client_id = client_id
        self._secret = client_secret
        self.redirect_uri = redirect_uri
        self.auth_url = auth_url.rstrip("/")
        self.api_url = api_url.rstrip("/")

    def refusal(self, error) -> str:
        """Atlassian's `error` and `error_description` (never the request, so no secret
        can be in it), cut short."""
        try:
            body = json.loads(error.response.body)
            said = " ".join(str(body[k]) for k in ("error", "error_description") if k in body)
        except (AttributeError, TypeError, ValueError):
            return ""
        return f": {said[:150]}" if said else ""

    async def _token_request(self, form: dict) -> dict:
        resp = await self._fetch(
            f"{self.auth_url}/oauth/token",
            "POST",
            body=json.dumps({"client_id": self.client_id, "client_secret": self._secret, **form}),
            headers={"Content-Type": "application/json"},
        )
        data = json.loads(resp.body or b"{}")
        if not data.get("access_token") or not data.get("refresh_token"):
            # Without offline_access the token would not be renewed.
            raise ProviderError(
                "no_refresh_token", "the Atlassian app must be asked for offline_access"
            )
        return {
            "access_token": data["access_token"],
            "refresh_token": data["refresh_token"],
            "expires_in": data.get("expires_in", 3600),
        }

    async def login(self, access_token: str) -> str:
        """Who the token is, from Jira itself (read:jira-user), so the app needs no
        User identity API (read:me): the first site the token reaches, then that
        site's `myself`."""
        headers = {"Authorization": f"Bearer {access_token}"}
        resp = await self._fetch(
            f"{self.api_url}/oauth/token/accessible-resources", "GET", headers=headers
        )
        sites = json.loads(resp.body)
        if not sites:
            raise ProviderError("no_site", "the token reaches no Jira site")
        resp = await self._fetch(
            f"{self.api_url}/ex/jira/{urllib.parse.quote(sites[0]['id'], safe='')}"
            "/rest/api/2/myself",
            "GET",
            headers=headers,
        )
        me = json.loads(resp.body)
        return me.get("emailAddress") or me["displayName"]

    async def exchange(self, code: str, verifier: str) -> dict:
        out = await self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri,
                # The sign-in URL carries a PKCE challenge: if Atlassian honours it, this
                # is needed; if it ignores it, so is this.
                "code_verifier": verifier,
            }
        )
        out["login"] = await self.login(out["access_token"])
        return out

    async def refresh(self, refresh_token: str) -> dict:
        try:
            return await self._token_request(
                {"grant_type": "refresh_token", "refresh_token": refresh_token}
            )
        except ProviderError as e:
            if e.error == DEAD_REFRESH:
                raise ProviderError("invalid_refresh_token", e.description) from None
            raise

    async def revoke(self, access_token: str) -> None:
        return None
