"""Router request handlers.

    /_assistant/health          no auth; for the load balancer's check
    /_assistant/oauth_callback  Hub OAuth callback (sign-in to the Hub)
    /_assistant/callback        Entra callback (the Assistant sign-in), relayed
                                to the user's server, which redeems the code
    /_assistant/status          JSON: server state and sign-in state
    /_assistant/logout          clears the router's cookies
    /sw.js                      a service worker that removes itself (no auth)
    /<anything else>            the OpenCode web UI on the user's server

Every request except /_assistant/health is authenticated with Hub OAuth. A
navigation request (a page load) additionally makes sure the user's named
server is running (starting it, with a waiting page) and that the Assistant
sign-in has been completed (redirecting to Entra, silently when possible).
"""

from __future__ import annotations

import json
import time
import urllib.parse

from jupyterhub.services.auth import HubOAuthCallbackHandler, HubOAuthenticated
from tornado import web, websocket
from tornado.escape import xhtml_escape
from tornado.log import app_log

from .hub import HubError
from .pages import QUOTES, STARTING_BODY, landing_public, landing_user, render
from .proxy import WebSocketRelay, proxy_http

SIGNIN_COOKIE = "assistant-signin"
# "Open the assistant" goes to the OpenCode web UI at /?assistant=open; a plain
# page load of / is the landing page.
OPEN_URL = "/?assistant=open"
TRY_AGAIN = "<p><a class='button' href='/_assistant/open'>Try again</a></p>"
# Entra errors that mean "a silent sign-in is not possible, ask the user".
INTERACTION_ERRORS = {"login_required", "interaction_required", "consent_required"}


class Base(HubOAuthenticated, web.RequestHandler):
    @property
    def hub(self):
        return self.settings["hub"]

    @property
    def conf(self):
        # Not `options`: that is the HTTP method handler's name.
        return self.settings["assistant"]

    @property
    def user_name(self) -> str:
        return self.current_user["name"]

    @property
    def user_token(self) -> str:
        return self.hub_auth.get_token(self)

    def check_xsrf_cookie(self):
        """Cross-site request protection for cookie-authenticated requests.

        HubAuth calls this before accepting the cookie. JupyterHub's own check
        wants an `_xsrf` token on every `fetch()` (Sec-Fetch-Mode: cors) and on
        every state-changing request, which OpenCode's web UI does not send.
        The router instead requires the browser's Fetch Metadata to say the
        request comes from this origin, and falls back to the Origin or Referer
        header for clients without it. A cross-site page can still *send* a
        request, but cannot read the answer, and here never gets one.
        """
        headers = self.request.headers
        site = headers.get("Sec-Fetch-Site")
        if site in ("same-origin", "none"):
            return
        if site is None:
            source = headers.get("Origin") or headers.get("Referer")
            if source:
                parsed = urllib.parse.urlparse(source)
                if parsed.netloc == self.request.host and parsed.scheme == self.request.protocol:
                    return
            elif self.request.method in ("GET", "HEAD", "OPTIONS"):
                # No metadata at all (a non-browser client with the cookie):
                # reading is allowed, changing is not.
                return
        raise web.HTTPError(403, "cross-site request refused")

    def is_navigation(self) -> bool:
        """A top-level page load: the one place a redirect to the Hub login or
        to Entra may happen. A frame (OpenCode's web UI opens iframes for its
        panels) is also a navigation to the browser, but a redirect inside it
        would be refused ("Unsafe attempt to load URL ... from frame") and the
        user would see nothing; frames are proxied like any other request."""
        headers = self.request.headers
        mode = headers.get("Sec-Fetch-Mode")
        dest = headers.get("Sec-Fetch-Dest")
        if mode:
            return mode == "navigate" and dest in (None, "document")
        return "text/html" in headers.get("Accept", "")

    def write_json(self, data: dict, status: int = 200):
        self.set_status(status)
        self.set_header("Content-Type", "application/json")
        self.finish(json.dumps(data))

    def page(self, title: str, body: str, status: int = 200, refresh: bool = False):
        self.set_status(status)
        self.set_header("Content-Type", "text/html; charset=utf-8")
        self.set_header("Cache-Control", "no-store")
        script = STARTING_SCRIPT if refresh else ""
        if status >= 400:
            body = f'<div class="boxed warn">{body}</div>'
        self.finish(render(self.conf.page_template, title, body, script))

    def write_error(self, status_code, **kwargs):
        exc = kwargs.get("exc_info", (None, None))[1]
        reason = getattr(exc, "log_message", None) or self._reason
        if getattr(exc, "args", None):
            reason = reason % exc.args
        self.page(
            f"{status_code} {self._reason}",
            f"<p>{xhtml_escape(str(reason))}</p><p><a href='/'>Back to the start page</a></p>",
            status_code,
        )

    async def start_signin(self, next_url: str, attempt: int = 1):
        """Ask the user's server for an authorize URL and send the browser there."""
        reply = await self.hub.server_api(
            self.user_name,
            self.user_token,
            "/assistant/auth/start",
            method="POST",
            body={"user": self.user_name},
        )
        url = reply["authorize_url"]
        extra = {}
        if attempt == 1:
            extra["prompt"] = "none"
        if self.conf.login_domain:
            extra["login_hint"] = f"{self.user_name}@{self.conf.login_domain}"
        if extra:
            url += "&" + urllib.parse.urlencode(extra)
        self.set_secure_cookie(
            SIGNIN_COOKIE,
            json.dumps(
                {
                    "state": reply["state"],
                    "user": self.user_name,
                    "next": next_url,
                    "attempt": attempt,
                }
            ),
            expires_days=None,
            httponly=True,
            secure=self.request.protocol == "https",
            samesite="Lax",
        )
        self.redirect(url)

    async def ensure_ready(self) -> bool:
        """Server running and (when required) signed in. Returns False after
        writing a page or a redirect."""
        name, token = self.user_name, self.user_token
        try:
            model = await self.hub.user_model(name, token)
        except HubError as e:
            self.page(
                "JupyterHub unavailable",
                f"<p>Could not reach JupyterHub: {xhtml_escape(e.message)}</p>",
                502,
            )
            return False
        state = self.hub.server_state(model)
        if state == "stopped":
            try:
                await self.hub.start_server(name, token, self.conf.spawn_options)
            except HubError as e:
                self.page(
                    "Could not start your server",
                    f"<p>JupyterHub refused to start the <code>{self.hub.server_name}</code> "
                    f"server: {xhtml_escape(e.message)}</p>",
                    502,
                )
                return False
            state = "pending:spawn"
        if state != "running":
            self.page(
                "Starting your assistant",
                STARTING_BODY,
                200,
                refresh=True,
            )
            return False
        if self.conf.signin:
            # The sign-in lives in the server's own process: a new server (a
            # new job) starts signed out, so the cache is keyed by the
            # server's start time as well as the user.
            cache = self.settings["signin_cache"]
            cache_key = (name, self.hub.server_started(model))
            if cache.get(cache_key, 0) < time.monotonic():
                try:
                    status = await self.hub.server_api(name, token, "/assistant/status")
                except HubError as e:
                    self.page(
                        "Server not ready",
                        "<p>Your server is running but did not answer: "
                        f"{xhtml_escape(e.message)}</p><p>Reload in a moment.</p>",
                        502,
                        refresh=True,
                    )
                    return False
                if status.get("signin_required") and not status.get("signed_in"):
                    next_url = self.request.uri
                    await self.start_signin(next_url)
                    return False
                cache[cache_key] = time.monotonic() + self.conf.signin_cache_seconds
        return True

    # -- WebSocket ----------------------------------------------------------


class Health(web.RequestHandler):
    def get(self):
        self.set_header("Content-Type", "application/json")
        self.finish('{"status": "ok"}')


# OpenCode's web UI registers a service worker that caches the app and answers
# page loads itself, so after a Hub restart or a new server a reload never
# reached the router and the user was never sent to sign in again. The router
# answers /sw.js itself, signed in or not, with a worker that removes itself:
# it clears its caches, unregisters and reloads the open tabs, which then load
# from the router.
SERVICE_WORKER = """\
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) await caches.delete(key);
    await self.registration.unregister();
    const tabs = await self.clients.matchAll({ type: "window" });
    for (const tab of tabs) tab.navigate(tab.url);
  })());
});
"""


class ServiceWorker(web.RequestHandler):
    def get(self):
        self.set_header("Content-Type", "application/javascript; charset=utf-8")
        self.set_header("Cache-Control", "no-store")
        self.finish(SERVICE_WORKER)


class OAuthCallback(HubOAuthCallbackHandler):
    pass


class Logout(Base):
    @web.authenticated
    async def get(self):
        # Sign the user out of the assistant on their server too (the holder
        # forgets the refresh token and empties the token files), then drop
        # this service's cookies.
        if self.conf.signin:
            try:
                await self.hub.server_api(
                    self.user_name, self.user_token, "/assistant/auth/logout", method="POST"
                )
            except HubError as e:
                app_log.warning("assistant logout on the server failed: %s", e.message)
        cache = self.settings["signin_cache"]
        for key in [k for k in cache if k[0] == self.user_name]:
            cache.pop(key, None)
        self.hub_auth.clear_cookie(self)
        self.clear_cookie(SIGNIN_COOKIE)
        hub_logout = self.conf.hub_url.rstrip("/") + "/hub/logout"
        self.page(
            "Signed out",
            "<p>Signed out of the assistant.</p>"
            f'<p><a class="button" href="{hub_logout}">Sign out of JupyterHub too</a>'
            '<a class="button alt2" href="/">Start page</a></p>',
        )


class Open(Base):
    """The way into the OpenCode web UI: the server running and signed in
    (as for any page load), then the UI."""

    @web.authenticated
    async def get(self):
        if await self.ensure_ready():
            self.redirect(OPEN_URL)


class Project(Base):
    """The landing page's choice of the directory the sandbox starts in."""

    @web.authenticated
    async def post(self):
        try:
            await self.hub.server_api(
                self.user_name,
                self.user_token,
                "/assistant/project",
                method="POST",
                body={"path": self.get_argument("path", "")},
            )
        except HubError as e:
            return self.page(
                "Directory not changed",
                f"<p>{xhtml_escape(e.message)}</p><p><a class='button' href='/'>Back</a></p>",
                400,
            )
        self.redirect("/")


class HubHome(web.RequestHandler):
    def get(self):
        self.redirect(self.settings["assistant"].hub_url + "/hub/home")


class Status(Base):
    @web.authenticated
    async def get(self):
        name, token = self.user_name, self.user_token
        try:
            model = await self.hub.user_model(name, token)
        except HubError as e:
            return self.write_json({"error": e.message}, status=502)
        state = self.hub.server_state(model)
        out = {"user": name, "server": state, "signed_in": None}
        if state == "running" and self.conf.signin:
            try:
                status = await self.hub.server_api(name, token, "/assistant/status")
                out["signed_in"] = bool(status.get("signed_in"))
                out["signin_required"] = bool(status.get("signin_required"))
                out["account"] = status.get("account")
                out["tokens"] = status.get("tokens")
                out["project_dir"] = status.get("project_dir")
            except HubError as e:
                out["server_error"] = e.message
        self.write_json(out)


class EntraCallback(Base):
    """Entra sends the browser back here with the code; the code is handed to
    the user's server, which holds the PKCE verifier and redeems it."""

    @web.authenticated
    async def get(self):
        raw = self.get_secure_cookie(SIGNIN_COOKIE, max_age_days=1 / 24)
        self.clear_cookie(SIGNIN_COOKIE)
        if not raw:
            return self.page(
                "Sign-in expired",
                f"<p>The sign-in took too long.</p>{TRY_AGAIN}",
                400,
            )
        pending = json.loads(raw)
        if pending.get("user") != self.user_name:
            return self.page(
                "Sign-in mismatch",
                "<p>This sign-in was started by another JupyterHub user.</p>",
                403,
            )
        state = self.get_argument("state", "")
        if not state or state != pending.get("state"):
            return self.page(
                "Sign-in mismatch",
                f"<p>The sign-in state does not match.</p>{TRY_AGAIN}",
                403,
            )
        next_url = pending.get("next") or "/"
        if not next_url.startswith("/") or next_url.startswith("//"):
            next_url = "/"

        error = self.get_argument("error", "")
        if error:
            description = self.get_argument("error_description", error)
            if error in INTERACTION_ERRORS and pending.get("attempt", 1) == 1:
                # The silent attempt failed (no Entra session, or it expired):
                # once more, letting Entra prompt.
                return await self.start_signin(next_url, attempt=2)
            app_log.warning(
                "entra sign-in failed for %s: %s %s", self.user_name, error, description
            )
            return self.page(
                "Sign-in failed",
                f"<p>Microsoft Entra ID reported: <code>{xhtml_escape(error)}</code></p>"
                f"<p>{xhtml_escape(description)}</p>{TRY_AGAIN}",
                400,
            )
        code = self.get_argument("code", "")
        try:
            result = await self.hub.server_api(
                self.user_name,
                self.user_token,
                "/assistant/auth/finish",
                method="POST",
                body={"code": code, "state": state},
            )
        except HubError as e:
            # The server answers 400 with the holder's error in the body.
            detail = e.message
            try:
                detail = json.loads(detail)
                detail = f"{detail.get('error')}: {detail.get('detail', '')}"
            except (ValueError, AttributeError):
                pass
            app_log.warning("entra sign-in finish failed for %s: %s", self.user_name, detail)
            return self.page(
                "Sign-in failed",
                f"<p>Your server could not complete the sign-in: "
                f"<code>{xhtml_escape(str(detail))}</code></p>{TRY_AGAIN}",
                400,
            )
        # The next page load asks the server once more and then caches under
        # the (user, server start) key; a positive entry is not made here
        # because the callback does not know which server it was for.
        app_log.info(
            "entra sign-in complete for %s as %s",
            self.user_name,
            (result or {}).get("account", {}).get("username"),
        )
        self.redirect(next_url)


class Main(Base, websocket.WebSocketHandler):
    """Everything else: the OpenCode web UI, HTTP and WebSocket."""

    # Browsers send the Hub cookie on the WebSocket upgrade; the Hub token is
    # then added for the hop to the user's server.
    def check_origin(self, origin):
        parsed = urllib.parse.urlparse(origin)
        return parsed.netloc == self.request.host and parsed.scheme == self.request.protocol

    def is_landing(self) -> bool:
        return (
            self.request.method == "GET"
            and self.path_args[0] == ""
            and self.is_navigation()
            and self.get_argument("assistant", "") != "open"
        )

    def prepare(self):
        if self.current_user is None:
            if self.is_landing():
                return self.page("NSLS-II Assistant", landing_public(self.settings["connections"]))
            if self.request.method == "GET" and self.is_navigation():
                self.redirect(self.get_login_url())
                return
            raise web.HTTPError(403, "not signed in to JupyterHub")

    async def landing(self):
        name, token = self.user_name, self.user_token
        try:
            model = await self.hub.user_model(name, token)
            state = self.hub.server_state(model)
            status = {}
            if state == "running":
                try:
                    status = await self.hub.server_api(name, token, "/assistant/status")
                except HubError as e:
                    app_log.warning("status of the server of %s: %s", name, e.message)
        except HubError as e:
            return self.page(
                "JupyterHub unavailable",
                f"<p>Could not reach JupyterHub: {xhtml_escape(e.message)}</p>",
                502,
            )
        self.page(
            "NSLS-II Assistant",
            landing_user(name, state, status, self.settings["connections"]),
            refresh=state.startswith("pending"),
        )

    async def get(self, path):
        if self.request.headers.get("Upgrade", "").lower() == "websocket":
            return await websocket.WebSocketHandler.get(self, path)
        return await self.http(path)

    async def post(self, path):
        return await self.http(path)

    async def put(self, path):
        return await self.http(path)

    async def delete(self, path):
        return await self.http(path)

    async def patch(self, path):
        return await self.http(path)

    async def head(self, path):
        return await self.http(path)

    async def options(self, path):
        return await self.http(path)

    def target(self, path: str) -> str:
        # Tornado hands the path decoded; it is quoted again so that a
        # decoded "?" or "#" cannot change the upstream URL, and a path that
        # climbs out of /opencode/ is refused.
        segments = path.lstrip("/").split("/")
        if any(seg in ("..", ".") for seg in segments):
            raise web.HTTPError(400, "bad path")
        quoted = "/".join(urllib.parse.quote(seg, safe="@:+,;=~!$&'()*-._") for seg in segments)
        url = self.hub.server_url(self.user_name, "/opencode/" + quoted)
        if self.request.query:
            url += "?" + self.request.query
        return url

    async def http(self, path: str):
        if self.is_landing():
            return await self.landing()
        if self.is_navigation() and self.request.method == "GET":
            ready = await self.ensure_ready()
            if not ready:
                return
        await proxy_http(
            self,
            self.target(path),
            self.user_token,
            validate_cert=self.conf.validate_cert,
            drop_cookies={self.hub_auth.cookie_name, SIGNIN_COOKIE, "_xsrf"},
        )

    def select_subprotocol(self, subprotocols):
        self._subprotocols = subprotocols or None
        return subprotocols[0] if subprotocols else None

    async def open(self, path):
        self.relay = WebSocketRelay(self)
        url = self.target(path).replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        try:
            await self.relay.connect(
                url,
                self.user_token,
                getattr(self, "_subprotocols", None),
                validate_cert=self.conf.validate_cert,
                drop_cookies={self.hub_auth.cookie_name, SIGNIN_COOKIE, "_xsrf"},
            )
        except Exception as e:  # noqa: BLE001
            app_log.warning("websocket to %s failed: %s", url, e)
            self.close(code=1011, reason="upstream unavailable")

    def on_message(self, message):
        self.relay.send(message)

    def on_close(self):
        if hasattr(self, "relay"):
            self.relay.close()


STARTING_SCRIPT = """
<script>
(function () {
  var quotes = %QUOTES%;
  var started = Date.now();
  var still = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
  var quote = document.getElementById('quote'), order = [], n = 0;
  function next() {
    if (n >= order.length) {
      order = quotes.map(function (_, i) { return i; });
      for (var i = order.length - 1; i > 0; i--) {
        var j = Math.floor(Math.random() * (i + 1)), t = order[i];
        order[i] = order[j]; order[j] = t;
      }
      n = 0;
    }
    return quotes[order[n++]];
  }
  if (quote) {
    quote.textContent = next();
    setInterval(function () {
      quote.classList.add('out');
      setTimeout(function () { quote.textContent = next(); quote.classList.remove('out'); },
                 still ? 0 : 600);
    }, still ? 12000 : 6000);
  }
  function poll() {
    fetch('/_assistant/status', {credentials: 'same-origin'})
      .then(function (r) { return r.json(); })
      .then(function (s) {
      // running: show OpenCode; stopped (a server that was stopping when the
      // page was made): reload, which starts a new one.
      if (s.server === 'running' || s.server === 'stopped') { location.reload(); return; }
      var msg = document.getElementById('msg');
      if (msg) {
        msg.textContent = s.server === 'pending:spawn' ? 'Waiting for a place on the cluster\u2026'
                                                       : 'Almost ready\u2026';
        if (Date.now() - started > 300000) {
          msg.textContent += ' This is taking longer than usual; the cluster may be busy.';
        }
      }
      setTimeout(poll, 2000);
    }).catch(function () { setTimeout(poll, 5000); });
  }
  setTimeout(poll, 2000);
})();
</script>
""".replace("%QUOTES%", json.dumps(QUOTES))
