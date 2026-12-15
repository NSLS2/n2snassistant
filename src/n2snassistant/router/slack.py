"""The router's Slack client (a read-only user token, rotating, PKCE, organization-wide).

The app is installed for the whole Slack Enterprise organization: the answer
has `is_enterprise_install: true`, no `team`, and `enterprise.id` names the
organization. The token reaches the workspaces the app has been added to, and
some Slack methods then need a `team_id`. A token for a single workspace or for
another organization is refused.

Slack accepts the code exchange without the app's client secret for a PKCE
app. It promises the same for a refresh only for a desktop redirect, and this
redirect is a web one, so the router uses the secret when one is configured
(N2SNASSISTANT_SLACK_CLIENT_SECRET) and otherwise tells the user, by name,
when Slack asks for it.

Slack's refresh tokens work once: the answer to a refresh carries the next
one. So a refresh is never repeated inside a call; if its answer is lost the
holder's next attempt meets `invalid_refresh_token` and the user connects
again. Every token is checked before it is handed on: it must be an
organization-wide token of the expected organization, and the answer must hold
an expiring user token and a refresh token; otherwise the token is revoked and
an error is returned."""

from __future__ import annotations

import json
import re
import urllib.parse

from .connections import Provider, ProviderError

ACCESS_RE = re.compile(r"^xoxe\.xoxp-[A-Za-z0-9-]{10,400}$")
REFRESH_RE = re.compile(r"^xoxe-[A-Za-z0-9-]{10,400}$")
# Slack's answers when a request needs the client secret (as slack-token sees them).
SECRET_NEEDED = {
    "bad_client_secret",
    "invalid_client_secret",
    "missing_client_secret",
    "invalid_arguments",
}
# A revoke of a token that is already gone is as good as a revoke.
GONE = {"token_revoked", "invalid_auth", "token_expired", "account_inactive"}
EXPIRES_MAX = 12 * 3600
# auth.test is tried twice at most; both tries fit in the broker's time budget
# (tests/test_timeouts.py).
AUTH_TEST_TIMEOUT = 8
# Errors that say nothing about the token: the network, a rate limit, Slack's
# own trouble.
TRANSIENT = {
    "unreachable",
    "ratelimited",
    "bad_answer",
    "service_unavailable",
    "internal_error",
    "fatal_error",
    "request_timeout",
}


def transient(error: str) -> bool:
    return error in TRANSIENT or error.startswith("http_5")


def token_source(data: dict) -> dict:
    """An install response holds the user token under authed_user; a refresh has it at the top."""
    source = data if "access_token" in data else data.get("authed_user")
    return source if isinstance(source, dict) else {}


class SlackApp(Provider):
    name = "slack"
    title = "Slack"
    description = (
        "Read-only access to the Slack channels you can read in the workspaces of the "
        "organization that the app has been added to, through the NSLS-II Assistant "
        "Slack app. It cannot open your direct messages, but a search can find text "
        "in them; the assistant's Slack skill leaves those results out."
    )

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        enterprise_id: str,
        redirect_uri: str,
        url: str = "https://slack.com",
        api_url: str = "https://slack.com/api",
        validate_cert: bool = True,
    ):
        super().__init__(validate_cert)
        self.client_id = client_id
        self._secret = client_secret
        self.enterprise_id = enterprise_id
        self.redirect_uri = redirect_uri
        self.url = url.rstrip("/")
        self.api_url = api_url.rstrip("/")

    async def _call(
        self, method: str, form: dict | None = None, bearer: str = "", timeout: float = 20, **auth
    ) -> dict:
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        resp = await self._fetch(
            f"{self.api_url}/{method}",
            "POST",
            body=urllib.parse.urlencode(form or {}),
            headers=headers,
            timeout=timeout,
            **auth,
        )
        try:
            data = json.loads(resp.body or b"{}")
        except ValueError:
            raise ProviderError("bad_answer", f"Slack's {method} did not answer JSON") from None
        # Every Slack answer says ok, true or false; one without it says nothing.
        if not isinstance(data, dict) or not isinstance(data.get("ok"), bool):
            raise ProviderError("bad_answer", f"Slack's {method} did not answer as Slack does")
        return data

    async def _who(self, access: str) -> dict:
        """auth.test for a new token, which must be an organization-wide
        install in the configured organization. A brief failure is tried once
        more (auth.test changes nothing); only a definite answer is a refusal
        (`wrong_organization`, or Slack's own error)."""
        for attempt in (1, 2):
            try:
                who = await self._call("auth.test", bearer=access, timeout=AUTH_TEST_TIMEOUT)
            except ProviderError as e:
                if attempt == 2 or not transient(e.error):
                    raise
                continue
            if not who.get("ok"):
                error = str(who.get("error", "auth_test_failed"))
                if attempt == 1 and transient(error):
                    continue
                raise ProviderError(error, "auth.test failed")
            if (
                not who.get("is_enterprise_install")
                or who.get("enterprise_id") != self.enterprise_id
            ):
                raise ProviderError(
                    "wrong_organization",
                    f"the token is not for the whole organization {self.enterprise_id}",
                )
            return who
        raise ProviderError("auth_test_failed", "auth.test failed")

    async def _access(self, form: dict) -> dict:
        if self._secret:
            data = await self._call(
                "oauth.v2.access", form, auth_username=self.client_id, auth_password=self._secret
            )
        else:
            data = await self._call("oauth.v2.access", {"client_id": self.client_id, **form})
        if not data.get("ok"):
            error = str(data.get("error", "unknown_error"))
            if error in SECRET_NEEDED and not self._secret:
                raise ProviderError(
                    "client_secret_needed",
                    "Slack wants the app's client secret for this request: set "
                    "N2SNASSISTANT_SLACK_CLIENT_SECRET on the router",
                )
            raise ProviderError(error, "Slack refused the token request")
        return data

    @staticmethod
    def _tokens(data: dict) -> dict:
        source = token_source(data)
        access, refresh = str(source.get("access_token", "")), str(source.get("refresh_token", ""))
        if not ACCESS_RE.match(access) or not REFRESH_RE.match(refresh):
            raise ProviderError(
                "no_refresh_token",
                "Slack did not send an expiring user token: token rotation must be on for the app",
            )
        try:
            expires = int(source.get("expires_in"))
        except (TypeError, ValueError):
            expires = 0
        return {
            "access_token": access,
            "refresh_token": refresh,
            "expires_in": min(expires, EXPIRES_MAX) if expires > 0 else 3600,
        }

    async def _revoke_quietly(self, access_token: str) -> None:
        if access_token:
            try:
                await self.revoke(access_token)
            except ProviderError:
                pass

    async def exchange(self, code: str, verifier: str) -> dict:
        data = await self._access(
            {"code": code, "code_verifier": verifier, "redirect_uri": self.redirect_uri}
        )
        access = str(token_source(data).get("access_token", ""))
        enterprise = data.get("enterprise")
        org_id = enterprise.get("id") if isinstance(enterprise, dict) else None
        org_name = enterprise.get("name") if isinstance(enterprise, dict) else None
        try:
            if not data.get("is_enterprise_install") or org_id != self.enterprise_id:
                team = data.get("team")
                team_id = team.get("id") if isinstance(team, dict) else None
                found = f"workspace {team_id}" if team_id else f"organization {org_id}"
                raise ProviderError(
                    "wrong_organization",
                    f"Slack gave the app access to {found}, not to the whole organization "
                    f"{self.enterprise_id}",
                )
            out = self._tokens(data)
            who = await self._who(access)
        except ProviderError as e:
            if not transient(e.error):
                await self._revoke_quietly(access)
            raise
        out["login"] = f"{who.get('user') or who.get('user_id')} in {org_name or org_id}"
        return out

    async def refresh(self, refresh_token: str) -> dict:
        """A new token set, only for an organization-wide install in the
        configured organization, as for the exchange: the refresh token comes
        from the caller, and its answer need not name the install, so
        auth.test is asked with the new token. A token that fails is revoked."""
        if not REFRESH_RE.match(refresh_token):
            raise ProviderError("invalid_refresh_token", "not a Slack refresh token")
        data = await self._access({"grant_type": "refresh_token", "refresh_token": refresh_token})
        access = str(token_source(data).get("access_token", ""))
        try:
            out = self._tokens(data)
            await self._who(access)
        except ProviderError as e:
            # A token that could not be checked is not revoked: nobody else
            # has it, and Slack may simply have been slow.
            if not transient(e.error):
                await self._revoke_quietly(access)
            raise
        return out

    async def revoke(self, access_token: str) -> None:
        data = await self._call("auth.revoke", bearer=access_token)
        if not data.get("ok") and data.get("error") not in GONE:
            raise ProviderError(
                str(data.get("error", "revoke_failed")), "Slack did not revoke the token"
            )
