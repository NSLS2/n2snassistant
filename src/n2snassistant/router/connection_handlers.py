"""The opt-in connections (GitHub, Slack, Microsoft 365) for the assistant: an opt-in page, the
browser's way to the provider and back, and the three endpoints the token
holder in the user's job calls. The holder keeps the PKCE verifier and the
tokens; this service only adds the provider's client secret where there is
one (see `connections.py`).

    GET  /_assistant/connections          the page: connected as ..., connect, renew, disconnect
    POST /_assistant/<provider>/connect   to the provider's authorize page
    GET  /_assistant/<provider>/callback  the provider sends the browser back with the code,
                                          which goes to the user's server (the holder)
    POST /_assistant/<provider>/renew     renew the token now
    POST /_assistant/<provider>/disconnect

    POST /_assistant/<provider>/exchange  code + verifier -> tokens and login
    POST /_assistant/<provider>/refresh   refresh token   -> new tokens
    POST /_assistant/<provider>/revoke    access token    -> {"ok": true}
        These three are called by the holder with `Authorization: token <the
        Hub API token of the user's server>`, which the Hub vouches for.
"""

from __future__ import annotations

import json
import time
import urllib.parse

from tornado import web
from tornado.escape import xhtml_escape
from tornado.log import app_log

from .connections import ProviderError
from .handlers import Base, PathOnlyLogs
from .hub import BROKER_VALIDATIONS, HOLDER_TIMEOUT, HubError, NotPermitted

# Calls per user per minute to the endpoints that may use a client secret.
BROKER_LIMIT = 30
# The longest token or code a broker call takes.
FIELD_MAX = 8192
PAGE_URL = "/_assistant/connections"
# Font Awesome brand icons, for a template that loads them.
ICONS = {
    "github": "fab fa-github",
    "slack": "fab fa-slack",
    "jira": "fab fa-jira",
    "m365": "fab fa-microsoft",
}
# What to do about an error the user can fix.
HINTS = {
    "wrong_organization": (
        "Slack gave the app access to a single workspace or to another organization. "
        "On Slack's page choose &ldquo;An organization&rdquo; (Brookhaven National Laboratory) "
        "and connect again."
    ),
    "client_secret_needed": (
        "The router needs the Slack app's client secret: tell the administrators."
    ),
    "no_refresh_token": (
        "The connection did not get a refresh token (for Slack, token rotation must be on): "
        "tell the administrators."
    ),
    "wrong_account": (
        "You signed in to Microsoft as someone other than your JupyterHub user. "
        "Connect again and choose your own account."
    ),
    "unexpected_token": (
        "Microsoft sent a token that is not the read-only token the assistant expects: "
        "tell the administrators."
    ),
}


def error_code(code: str) -> str:
    return f'<div class="boxed warn"><p>Error: <code>{xhtml_escape(code)}</code></p></div>'


def failure(detail: str) -> str:
    """The page text for an error answer of the user's server: the hint or detail
    first, then the code."""
    try:
        answer = json.loads(detail)
        code, more = str(answer.get("error", detail)), str(answer.get("detail", ""))
    except (ValueError, AttributeError):
        code, more = detail, ""
    text = ""
    if code in HINTS:
        text += f"<p>{HINTS[code]}</p>"
    if more:
        text += f"<p>{xhtml_escape(more)}</p>"
    if not text:
        text = "<p>The connection could not be completed.</p>"
    return text + error_code(code)


def start_failure(detail: str) -> str:
    """The page text when the user's server refused to start a connection."""
    try:
        code = str(json.loads(detail).get("error", detail))
    except (ValueError, AttributeError):
        code = detail
    if code == "unknown_provider":
        return (
            "<p>The OpenCode server does not know this connection yet. Stop it and "
            "start it again on the Server page.</p>"
        )
    return "<p>The connection could not be started.</p>" + error_code(code)


def cookie_name(provider: str) -> str:
    return f"assistant-{provider}"


class ConnectionBase(Base):
    async def prepare(self):
        await super().prepare()
        providers = self.settings["connections"]
        if not providers or (self.path_args and self.path_args[0] not in providers):
            raise web.HTTPError(404, "not configured")

    @property
    def provider(self):
        return self.settings["connections"][self.path_args[0]]


class ConnectionsPage(ConnectionBase):
    @web.authenticated
    async def get(self):
        if not await self.ensure_ready():
            return
        try:
            status = await self.hub.server_api(self.user_name, self.user_token, "/assistant/status")
        except HubError as e:
            return self.page(
                "Connections",
                f"<p>The OpenCode server did not answer: {xhtml_escape(e.message)}</p>",
                502,
            )
        states = status.get("connections") or {}
        sections = [
            self.section(p, states.get(name) or {})
            for name, p in self.settings["connections"].items()
        ]
        self.page(
            "Connections",
            "<p>Connect your own accounts so the assistant can use them for you. Each "
            "connection is optional and yours alone, and only reads unless it says "
            "otherwise.</p>"
            + '<div class="panels">'
            + "".join(sections)
            + "</div>"
            + '<div class="actions"><a class="button reversed" href="/">Home</a>'
            '<a class="button" href="/_assistant/open">Open the assistant</a></div>',
        )

    @staticmethod
    def section(provider, state: dict) -> str:
        name, title = provider.name, xhtml_escape(provider.title)
        if state.get("connected"):
            valid = ""
            if state.get("expires_at"):
                minutes = max(0, int((state["expires_at"] - time.time()) / 60))
                left = (
                    f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"
                )
                valid = f" The token is valid for about {left} and is renewed automatically."
            body = (
                f"<p>Connected as <code>{xhtml_escape(str(state.get('login')))}</code>.{valid}</p>"
                f'<div class="actions"><form method="post" action="/_assistant/{name}/renew">'
                '<button class="button">Renew now</button></form>'
                f'<form method="post" action="/_assistant/{name}/disconnect">'
                '<button class="button alt2">Disconnect</button></form></div>'
            )
        else:
            body = (
                f"<p>Not connected. {xhtml_escape(provider.description)}</p>"
                f'<div class="actions"><form method="post" action="/_assistant/{name}/connect">'
                f'<button class="button reversed">Connect {title}</button></form></div>'
            )
        if state.get("error"):
            body += (
                '<div class="boxed warn"><p>Last error: '
                f"<code>{xhtml_escape(str(state['error'].get('error')))}</code></p></div>"
            )
        body += provider.help
        icon = ICONS.get(name, "")
        return f'<div class="panel"><h3><span class="{icon}"></span> {title}</h3>{body}</div>'


class OldGitHubPage(Base):
    """The page of 0.0.8 and 0.0.9."""

    @web.authenticated
    def get(self):
        self.redirect(PAGE_URL)


class Connect(ConnectionBase):
    @web.authenticated
    async def post(self, name):
        try:
            reply = await self.hub.server_api(
                self.user_name,
                self.user_token,
                f"/assistant/connections/{name}/start",
                method="POST",
                body={},
            )
        except HubError as e:
            return self.page("Connections", start_failure(e.message), 502)
        self.set_state_cookie(
            cookie_name(name),
            json.dumps({"state": reply["state"], "user": self.user_name, "app": self.app_mode}),
        )
        url = reply["authorize_url"]
        if self.provider.login_hint and self.conf.login_domain:
            hint = {"login_hint": f"{self.user_name}@{self.conf.login_domain}"}
            url += "&" + urllib.parse.urlencode(hint)
        self.redirect(url)


class Callback(ConnectionBase):
    callback_page = True

    @web.authenticated
    async def get(self, name):
        raw = self.pop_state_cookie(cookie_name(name))
        if self.signed_out_here():  # a connect still under way at Sign out
            # Asked on an ordinary page (this one is sandboxed), without the code.
            return self.redirect("/_assistant/signin")
        again = f"<p><a class='button' href='{PAGE_URL}'>Try again</a></p>"
        if not raw:
            return self.page("Connections", "<p>The connection took too long.</p>" + again, 400)
        pending = json.loads(raw)
        self._app = bool(pending.get("app"))
        if pending.get("user") != self.user_name:
            return self.page(
                "Connections", "<p>This was started by another JupyterHub user.</p>", 403
            )
        state = self.get_argument("state", "")
        if not state or state != pending.get("state"):
            return self.page("Connections", "<p>The state does not match.</p>" + again, 403)
        error = self.get_argument("error", "")
        if error:
            more = self.get_argument("error_description", "")[:300]
            text = f"<p>{xhtml_escape(more)}</p>" if more else "<p>The sign-in was refused.</p>"
            text += error_code(error)
            return self.page("Not connected", text + again, 400)
        try:
            result = await self.hub.server_api(
                self.user_name,
                self.user_token,
                f"/assistant/connections/{name}/finish",
                method="POST",
                body={"code": self.get_argument("code", ""), "state": state},
                timeout=HOLDER_TIMEOUT,
            )
        except HubError as e:
            app_log.warning("%s connect failed for %s: %r", name, self.user_name, e.message)
            return self.page("Not connected", failure(e.message) + again, 400)
        app_log.info("%s connected for %s as %r", name, self.user_name, result.get("login"))
        self.redirect(PAGE_URL)


class Renew(ConnectionBase):
    @web.authenticated
    async def post(self, name):
        try:
            await self.hub.server_api(
                self.user_name,
                self.user_token,
                f"/assistant/connections/{name}/refresh",
                method="POST",
                timeout=HOLDER_TIMEOUT,
            )
        except HubError as e:
            app_log.warning("%s renew failed for %s: %r", name, self.user_name, e.message)
            return self.page(
                "Not renewed",
                failure(e.message) + f"<p><a class='button' href='{PAGE_URL}'>Back</a></p>",
                400,
            )
        self.redirect(PAGE_URL)


class Disconnect(ConnectionBase):
    @web.authenticated
    async def post(self, name):
        try:
            await self.hub.server_api(
                self.user_name,
                self.user_token,
                f"/assistant/connections/{name}/logout",
                method="POST",
                timeout=HOLDER_TIMEOUT,
            )
        except HubError as e:
            app_log.warning("%s disconnect failed for %s: %r", name, self.user_name, e.message)
        self.redirect(PAGE_URL)


class BrokerBase(PathOnlyLogs, web.RequestHandler):
    """The holder's calls: authenticated by the Hub token of the user's server,
    never by a browser cookie."""

    async def prepare(self):
        providers = self.settings["connections"]
        if not providers or self.path_args[0] not in providers:
            raise web.HTTPError(404, "not configured")
        self.provider = providers[self.path_args[0]]
        if not self.provider.brokered:
            raise web.HTTPError(404, "not configured")
        scheme, _, token = self.request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "token" or not token or len(token) > FIELD_MAX:
            raise web.HTTPError(401, "a Hub token is required")
        # The limits below are by user, which a token only names once the Hub
        # has checked it: so the checks in flight at once are limited, and a
        # flood of tokens that are not valid cannot reach the rest of the router.
        if self.settings["broker_validating"] >= BROKER_VALIDATIONS:
            raise web.HTTPError(429, "too many requests")
        self.settings["broker_validating"] += 1
        try:
            self.user_name = await self.settings["hub"].token_user(token)
        except NotPermitted:
            raise web.HTTPError(403, "this user may not use the assistant") from None
        except HubError:
            raise web.HTTPError(401, "not a valid Hub token") from None
        finally:
            self.settings["broker_validating"] -= 1
        # Revokes are counted apart: a revoke only ever ends a token, and one
        # refused because of other calls would leave the old token valid. Each
        # follows a refresh or a disconnect, so a user never needs more.
        now = time.monotonic()
        calls = self.settings["broker_revokes" if isinstance(self, Revoke) else "broker_calls"]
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
        try:
            size = len(value.encode())
        except UnicodeEncodeError:  # a lone surrogate, which JSON allows
            raise web.HTTPError(400, f"{name} is not text") from None
        if size > FIELD_MAX:
            raise web.HTTPError(400, f"{name} is too long")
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
        except ProviderError as e:
            app_log.warning(
                "%s %s for %s refused: %r (%r)",
                self.provider.name,
                what,
                self.user_name,
                e.error,
                e.description,
            )
            return self.reply({"ok": False, "error": e.error, "detail": e.description}, 400)
        self.reply({"ok": True, **(out or {})})


class Exchange(BrokerBase):
    async def post(self, name):
        verifier = self.field("code_verifier")
        await self.call("exchange", self.provider.exchange(self.field("code"), verifier))


class Refresh(BrokerBase):
    async def post(self, name):
        await self.call("refresh", self.provider.refresh(self.field("refresh_token")))


class Revoke(BrokerBase):
    async def post(self, name):
        await self.call("revoke", self.provider.revoke(self.field("access_token")))
