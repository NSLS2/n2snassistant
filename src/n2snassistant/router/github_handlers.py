"""GitHub for the assistant (optional): an opt-in page, the browser's way to
GitHub and back, and the three endpoints the token holder in the user's job
calls. The holder keeps the PKCE verifier and the tokens; this service only
adds the GitHub App's client secret (see `github.py`).

    GET  /_assistant/github             the page: connected as ..., connect, disconnect
    POST /_assistant/github/connect     to GitHub's authorize page
    GET  /_assistant/github/callback    GitHub sends the browser back with the code,
                                        which goes to the user's server (the holder)
    POST /_assistant/github/disconnect

    POST /_assistant/github/exchange    code + verifier -> tokens and login
    POST /_assistant/github/refresh     refresh token   -> new tokens
    POST /_assistant/github/revoke      access token    -> {"ok": true}
        These three are called by the holder with `Authorization: token <the
        Hub API token of the user's server>`, which the Hub vouches for.
"""

from __future__ import annotations

import json
import time

from tornado import web
from tornado.escape import xhtml_escape
from tornado.log import app_log

from .github import GitHubError
from .handlers import Base
from .hub import HubError

GITHUB_COOKIE = "assistant-github"
# Calls per user per minute to the endpoints that use the client secret.
BROKER_LIMIT = 30


class GitHubBase(Base):
    def prepare(self):
        if self.settings.get("github") is None:
            raise web.HTTPError(404, "GitHub is not configured")


class GitHubPage(GitHubBase):
    @web.authenticated
    async def get(self):
        if not await self.ensure_ready("/_assistant/github"):
            return
        try:
            status = await self.hub.server_api(self.user_name, self.user_token, "/assistant/status")
        except HubError as e:
            return self.page(
                "GitHub", f"<p>Your server did not answer: {xhtml_escape(e.message)}</p>", 502
            )
        gh = status.get("github") or {}
        if gh.get("connected"):
            body = (
                f"<p>Connected as <code>{xhtml_escape(str(gh.get('login')))}</code>. "
                "The token is in <code>creds/github/token</code> for this assistant session and is "
                "renewed automatically.</p>"
                "<form method='post' action='/_assistant/github/disconnect'>"
                "<button>Disconnect</button></form>"
            )
        else:
            body = (
                "<p>Not connected. Connecting gives this assistant session read-only access to the "
                "repositories you can read, through the NSLS-II Assistant GitHub App.</p>"
                "<form method='post' action='/_assistant/github/connect'>"
                "<button>Connect GitHub</button></form>"
            )
            if gh.get("error"):
                body += (
                    f"<p>Last error: <code>{xhtml_escape(str(gh['error'].get('error')))}</code></p>"
                )
        self.page("GitHub", body + "<p><a href='/'>Back to the assistant</a></p>")


class GitHubConnect(GitHubBase):
    @web.authenticated
    async def post(self):
        try:
            reply = await self.hub.server_api(
                self.user_name, self.user_token, "/assistant/github/start", method="POST", body={}
            )
        except HubError as e:
            return self.page("GitHub", f"<p>Could not start: {xhtml_escape(e.message)}</p>", 502)
        self.set_secure_cookie(
            GITHUB_COOKIE,
            json.dumps({"state": reply["state"], "user": self.user_name}),
            expires_days=None,
            httponly=True,
            secure=self.request.protocol == "https",
            samesite="Lax",
        )
        self.redirect(reply["authorize_url"])


class GitHubCallback(GitHubBase):
    @web.authenticated
    async def get(self):
        raw = self.get_secure_cookie(GITHUB_COOKIE, max_age_days=1 / 24)
        self.clear_cookie(GITHUB_COOKIE)
        again = "<p><a href='/_assistant/github'>Try again</a></p>"
        if not raw:
            return self.page("GitHub", "<p>The connection took too long.</p>" + again, 400)
        pending = json.loads(raw)
        if pending.get("user") != self.user_name:
            return self.page("GitHub", "<p>This was started by another JupyterHub user.</p>", 403)
        state = self.get_argument("state", "")
        if not state or state != pending.get("state"):
            return self.page("GitHub", "<p>The state does not match.</p>" + again, 403)
        error = self.get_argument("error", "")
        if error:
            return self.page(
                "GitHub not connected", f"<p><code>{xhtml_escape(error)}</code></p>" + again, 400
            )
        try:
            result = await self.hub.server_api(
                self.user_name,
                self.user_token,
                "/assistant/github/finish",
                method="POST",
                body={"code": self.get_argument("code", ""), "state": state},
            )
        except HubError as e:
            detail = e.message
            try:
                detail = json.loads(detail).get("error", detail)
            except (ValueError, AttributeError):
                pass
            app_log.warning("github connect failed for %s: %s", self.user_name, detail)
            return self.page(
                "GitHub not connected",
                f"<p><code>{xhtml_escape(str(detail))}</code></p>" + again,
                400,
            )
        app_log.info("github connected for %s as %s", self.user_name, result.get("login"))
        self.redirect("/_assistant/github")


class GitHubDisconnect(GitHubBase):
    @web.authenticated
    async def post(self):
        try:
            await self.hub.server_api(
                self.user_name, self.user_token, "/assistant/github/logout", method="POST"
            )
        except HubError as e:
            app_log.warning("github disconnect failed for %s: %s", self.user_name, e.message)
        self.redirect("/_assistant/github")


class BrokerBase(web.RequestHandler):
    """The holder's calls: authenticated by the Hub token of the user's server,
    never by a browser cookie."""

    async def prepare(self):
        self.github = self.settings.get("github")
        if self.github is None:
            raise web.HTTPError(404, "GitHub is not configured")
        scheme, _, token = self.request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "token" or not token:
            raise web.HTTPError(401, "a Hub token is required")
        try:
            self.user_name = await self.settings["hub"].token_user(token)
        except HubError:
            raise web.HTTPError(401, "not a valid Hub token") from None
        now = time.monotonic()
        calls = self.settings["github_calls"]
        recent = [t for t in calls.get(self.user_name, []) if now - t < 60]
        if len(recent) >= BROKER_LIMIT:
            raise web.HTTPError(429, "too many requests")
        calls[self.user_name] = [*recent, now]
        try:
            self.body = json.loads(self.request.body or b"{}")
        except ValueError:
            raise web.HTTPError(400, "body must be JSON") from None
        if not isinstance(self.body, dict):
            raise web.HTTPError(400, "body must be a JSON object")

    def field(self, name: str) -> str:
        value = self.body.get(name)
        if not isinstance(value, str) or not value:
            raise web.HTTPError(400, f"{name} is required")
        return value

    def reply(self, data: dict, status: int = 200):
        self.set_status(status)
        self.set_header("Content-Type", "application/json")
        self.set_header("Cache-Control", "no-store")
        self.finish(json.dumps(data))

    def write_error(self, status_code, **kwargs):
        exc = kwargs["exc_info"][1] if "exc_info" in kwargs else None
        detail = getattr(exc, "log_message", None) or self._reason
        self.reply({"ok": False, "error": f"http_{status_code}", "detail": detail}, status_code)

    async def call(self, what: str, coro):
        try:
            out = await coro
        except GitHubError as e:
            app_log.warning("github %s for %s refused: %s", what, self.user_name, e.error)
            return self.reply({"ok": False, "error": e.error, "detail": e.description}, 400)
        self.reply({"ok": True, **(out or {})})


class GitHubExchange(BrokerBase):
    async def post(self):
        verifier = self.field("code_verifier")
        await self.call("exchange", self.github.exchange(self.field("code"), verifier))


class GitHubRefresh(BrokerBase):
    async def post(self):
        await self.call("refresh", self.github.refresh(self.field("refresh_token")))


class GitHubRevoke(BrokerBase):
    async def post(self):
        await self.call("revoke", self.github.revoke(self.field("access_token")))
