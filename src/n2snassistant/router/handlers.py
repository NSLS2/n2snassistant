"""Router request handlers, on several host names (see the README, "Host names").

The router's own host name (--public-url):

    /_assistant/health          no auth; for the load balancer's check
    /_assistant/open            the server running and signed in, then a ticket
                                for the user's own web UI host name (Open)
    /_assistant/signin          the same, then the landing page; a POST (same
                                origin) starts a stopped server, and is "Sign
                                in again" after Sign out
    /_assistant/oauth_callback  Hub OAuth callback (sign-in to the Hub)
    /_assistant/callback        Entra callback (the Assistant sign-in), relayed
                                to the user's server, which redeems the code
    /_assistant/status          JSON: server state and sign-in state
    /_assistant/server          the user's server: Start, Stop, Delete
    /_assistant/app/...         the start, Connections and Server pages (and their forms) in
                                the app window's template; ?scheme=light|dark keeps the
                                OpenCode theme in a cookie
    /_assistant/logout          GET asks, POST signs out (server, connections, cookies)
    /sw.js                      a service worker that removes itself (no auth)
    /                           the landing page; any other page load goes to Open

Each user's own web UI host name, <label>.<--ui-url host> (ui_label):

    /_assistant/health          no auth
    /_assistant/enter           the two ends of the ticket hand-off (Enter)
    /_assistant/*               otherwise a sandboxed 404 (Reserved)
    /sw.js, the icons           no auth, as on the router's host name
    /<anything else>            the OpenCode web UI on the user's server, with
                                this host's own session cookie (OpenCode)

The --ui-url host name itself: /_assistant/health, /sw.js, the icons, and a
page load goes to Open (UiHome). Any other name below it is a 404 (NotHere).

On the router's host name every request except /_assistant/health,
/_assistant/hub, /sw.js, the icons and the static files is authenticated with
Hub OAuth, and a page load of Open makes sure the user's named server is
running (a waiting page while it starts; a stopped one is started only by the
user's own POST, a Start button) and that the Assistant sign-in has been
completed (redirecting to Entra, silently when possible).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
import urllib.parse

from jupyterhub.services.auth import HubOAuthCallbackHandler, HubOAuthenticated
from tornado import web, websocket
from tornado.escape import xhtml_escape
from tornado.log import app_log

from .. import __version__
from ..urls import without_token
from .hub import BROKER_CALL_TIMEOUT, HOLDER_TIMEOUT, HubError
from .logs import PathOnlyLogs
from .pages import (
    APP_PREFIX,
    APP_TEMPLATE,
    COPY_SCRIPT,
    QUOTES,
    SCHEMES,
    START_FORM_SCRIPT,
    STARTING_BODY,
    app_links,
    app_nav,
    app_path,
    app_redirect,
    landing_public,
    landing_user,
    render,
    server_page,
)
from .proxy import WebSocketRelay, proxy_http

SIGNIN_COOKIE = "assistant-signin"
# The OpenCode theme the app pages follow (light or dark), set by ?scheme=.
SCHEME_COOKIE = "assistant-scheme"
SCHEME_DAYS = 30
# The web UI's session on its own host name (see Enter and OpenCode): a random
# id; the router keeps what it stands for (settings["sessions"]).
UI_COOKIE = "assistant-ui"
# Web UI sessions one user may hold at once (one per browser: a new hand-off
# replaces the browser's own).
SESSIONS_PER_USER = 16
# The web UI's host name for one user: a label of this many characters
# (ui_label) in front of the --ui-url host name.
UI_LABEL_LENGTH = 20
# The web UI host's half of a hand-off: a nonce in a cookie there, its hash in
# the ticket, so a ticket is redeemed only by the browser that asked for it.
UI_NONCE_COOKIE = "assistant-ui-nonce"
UI_SESSION_DAYS = 1
# Set by Sign out on the router's host name, with the user's sign-out time:
# until a same-origin "Sign in again" (a POST), nothing signs the user in
# again on a mere page load.
SIGNED_OUT_COOKIE = "assistant-signed-out"
SIGNED_OUT_DAYS = 30
TICKET_SECONDS = 60
# Hand-offs one user may have under way, and the longest path one goes on to.
TICKETS_PER_USER = 8
NEXT_MAX = 2048
# Open at once, per user, on the web UI's host name (OpenCode keeps one or two
# event streams and a WebSocket per terminal open in each tab). The page's
# scripts and styles (ASSET_PREFIX) are counted apart: a page load asks for
# about a hundred at once, and they are short (ASSET_TIMEOUT), so they can
# neither be refused for other requests nor hold a connection open.
REQUESTS_PER_USER = 256
ASSETS_PER_USER = 512
WEBSOCKETS_PER_USER = 64
# Request bodies held for the web UI at once, per user and for the whole
# router: reserved by their Content-Length after sign-in, before any of the
# body is read.
BODY_PER_USER = 64 << 20
BODY_TOTAL = 256 << 20
ASSET_PREFIX = "/_assets/"
# Seconds the Server page waits for the server's versions, and for its AI
# gateway usage (the holder waits up to 5 s for the gateway).
VERSION_TIMEOUT = 3
USAGE_TIMEOUT = 7
ASSET_TIMEOUT = 60
# "Open the assistant": the server running and signed in, then the web UI.
OPEN_URL = "/_assistant/open"


def ui_label(secret: bytes | str, user: str) -> str:
    """The user's own label in front of the web UI's host name: the same for
    as long as the cookie secret, so what the browser keeps for the web UI
    (OpenCode's settings) stays, and no other user's pages share the origin.
    Keyed, so the host name tells nobody the user name, and nobody but the
    router can make a link to another user's web UI."""
    key = secret.encode() if isinstance(secret, str) else secret
    digest = hmac.new(key, b"assistant-ui-host\0" + user.encode(), hashlib.sha256).digest()
    return base64.b32encode(digest).decode().lower()[:UI_LABEL_LENGTH]


def user_ui_url(settings: dict, user: str) -> str:
    """The user's web UI: --ui-url with the user's label in front."""
    parts = urllib.parse.urlsplit(settings["assistant"].ui_url)
    return f"{parts.scheme}://{ui_label(settings['cookie_secret'], user)}.{parts.netloc}"


def host_label(request) -> str:
    """The first label of the request's host name (the router serves the web UI
    only on <label>.<the --ui-url host name>)."""
    return request.host_name.split(".", 1)[0]


def same_origin(request) -> bool:
    """Whether a request comes from a page of its own origin: the browser's
    Fetch Metadata, else the Origin or Referer header. Without any of them (a
    client that is not a browser) reading is allowed, changing is not."""
    headers = request.headers
    site = headers.get("Sec-Fetch-Site")
    if site in ("same-origin", "none"):
        return True
    if site is None:
        source = headers.get("Origin") or headers.get("Referer")
        if source:
            parsed = urllib.parse.urlparse(source)
            return parsed.netloc == request.host and parsed.scheme == request.protocol
        return request.method in ("GET", "HEAD", "OPTIONS")
    return False


def is_navigation(request) -> bool:
    """A top-level page load: the one place a redirect to the Hub login or
    to Entra may happen. A frame (OpenCode's web UI opens iframes for its
    panels) is also a navigation to the browser, but a redirect inside it
    would be refused ("Unsafe attempt to load URL ... from frame") and the
    user would see nothing; frames are proxied like any other request."""
    headers = request.headers
    mode = headers.get("Sec-Fetch-Mode")
    dest = headers.get("Sec-Fetch-Dest")
    if mode:
        return mode == "navigate" and dest in (None, "document")
    return "text/html" in headers.get("Accept", "")


def opencode_path(path: str, query: str) -> str:
    """The upstream path of a web UI request, under the user's server's
    /opencode/. Tornado hands the path decoded; it is quoted again so that a
    decoded "?" or "#" cannot change the upstream URL, and a path that climbs
    out of /opencode/ is refused. A token in the query stays here."""
    segments = path.lstrip("/").split("/")
    if any(seg in ("..", ".") for seg in segments):
        raise web.HTTPError(400, "bad path")
    quoted = "/".join(urllib.parse.quote(seg, safe="@:+,;=~!$&'()*-._") for seg in segments)
    query = without_token(query)
    return "/opencode/" + quoted + ("?" + query if query else "")


TRY_AGAIN = "<p><a class='button' href='/_assistant/open'>Try again</a></p>"
# Entra errors that mean "a silent sign-in is not possible, ask the user".
INTERACTION_ERRORS = {"login_required", "interaction_required", "consent_required"}


class Base(PathOnlyLogs, HubOAuthenticated, web.RequestHandler):
    form_posts_only = True
    callback_page = False

    async def prepare(self):
        # HubAuthenticated.get_current_user asks the Hub synchronously, which
        # blocks the router's event loop for every request with an unknown
        # token. Asked here without blocking, the answer is kept on the
        # handler and get_current_user uses it.
        # Nothing on this host name is a WebSocket; JupyterHub would take a
        # ?token= on a WebSocket handshake whatever allow_token_in_url says.
        if self.request.headers.get("Sec-Fetch-Mode", "").lower() == "websocket":
            raise web.HTTPError(400, "no WebSocket here")
        if self.app_mode and self.request.method == "GET":
            chosen = self.get_query_argument("scheme", None)
            if chosen is not None:
                self.set_scheme(chosen)
        user = await self.hub_auth.get_user(self, sync=False)
        # A signed-out request is sent to the Hub with its URI kept as the
        # place to return to; JupyterHub holds that for up to 20 minutes.
        if user is None and len(self.request.uri) > 2048:
            raise web.HTTPError(414)
        # JupyterHub calls check_xsrf_cookie only when it decides to (5.0 to
        # 5.4.4 skipped it for every no-cors request): a request with the
        # cookie that changes something is checked here too.
        if self.request.method not in ("GET", "HEAD", "OPTIONS") and not getattr(
            self, "_token_authenticated", False
        ):
            self.check_xsrf_cookie()
        # The router's own controls take a form POST only: a browser report
        # (a CSP violation report is a POST with this origin's cookies) or any
        # other body must not press them.
        if self.request.method == "POST" and self.form_posts_only:
            kind = self.request.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if kind not in ("application/x-www-form-urlencoded", "multipart/form-data"):
                raise web.HTTPError(415, "a form is expected")

    # The router's own short-lived state cookies. On HTTPS they are __Host-
    # cookies (Secure, Path=/, no Domain), so a site on a sibling host name
    # cannot set one for this host (cookie tossing).
    def _cookie(self, name: str) -> tuple[str, bool]:
        https = self.request.protocol == "https"
        return (f"__Host-{name}" if https else name), https

    @property
    def app_mode(self) -> bool:
        """The app window's pages: under APP_PREFIX, or a callback that began there."""
        path = self.request.path
        return (
            path == APP_PREFIX or path.startswith(APP_PREFIX + "/") or getattr(self, "_app", False)
        )

    @property
    def scheme(self) -> str:
        """The scheme the user's OpenCode uses ("" for the system's), from the cookie."""
        if not hasattr(self, "_scheme"):
            value = self.get_cookie(self._cookie(SCHEME_COOKIE)[0], "")
            self._scheme = value if value in SCHEMES else ""
        return self._scheme

    def set_scheme(self, value: str) -> None:
        full, https = self._cookie(SCHEME_COOKIE)
        self._scheme = value if value in SCHEMES else ""
        if self._scheme:
            self.set_cookie(
                full,
                self._scheme,
                expires_days=SCHEME_DAYS,
                httponly=True,
                secure=https,
                samesite="Lax",
                path="/",
            )
        else:
            self.clear_cookie(full, path="/", secure=https, samesite="Lax")

    def redirect(self, url, *args, **kwargs):
        super().redirect(app_path(url) if self.app_mode else url, *args, **kwargs)

    def set_state_cookie(self, name: str, value: str) -> None:
        full, https = self._cookie(name)
        self.set_secure_cookie(
            full, value, expires_days=None, httponly=True, secure=https, samesite="Lax", path="/"
        )

    def signed_out_here(self) -> bool:
        """Signed out and not signed in again since (SignIn.post), or this
        browser's signed-out cookie."""
        user = self.user_name
        if self.settings["signed_out"].get(user, 0) > self.settings["signin_again"].get(user, 0):
            return True
        full, _ = self._cookie(SIGNED_OUT_COOKIE)
        return self.get_secure_cookie(full, max_age_days=SIGNED_OUT_DAYS) is not None

    def end_open_requests(self) -> None:
        """Close what the user's web UI still has open (WebSockets, streams),
        and forget its sessions."""
        sessions = self.settings["sessions"]
        for sid in [sid for sid, entry in sessions.items() if entry[0] == self.user_name]:
            del sessions[sid]
        # Each request leaves the set itself when it is really over (forget),
        # so one whose upstream lingers after end() still counts.
        for handler in list(self.settings["open_requests"].get(self.user_name, ())):
            try:
                handler.end()
            except Exception as e:  # noqa: BLE001
                app_log.warning("closing a request of %s at sign-out: %r", self.user_name, e)

    def signed_out_page(self, next_url: str = ""):
        """Instead of a sign-in after Sign out: a button, a same-origin POST,
        which no page on another origin (the web UI's included) can press."""
        hidden = f'<input type="hidden" name="next" value="{xhtml_escape(next_url)}">'
        self.page(
            "Signed out",
            "<p>You signed out of the assistant. Sign in again to use it.</p>"
            '<div class="actions"><form class="starts" method="post" action="/_assistant/signin">'
            f'{hidden if next_url else ""}<button class="button">Sign in again</button></form>'
            '<a class="button alt2" href="/">Start page</a></div>',
        )

    def start_page(self, next_url: str = ""):
        """Instead of starting a stopped server on a page load: a button, a
        same-origin POST (SignIn.post), so that only the user starts it."""
        hidden = f'<input type="hidden" name="next" value="{xhtml_escape(next_url)}">'
        self.page(
            "OpenCode is stopped",
            "<p>The OpenCode server is not running.</p>"
            '<div class="actions"><form class="starts" method="post" action="/_assistant/signin">'
            f"{hidden if next_url else ''}"
            '<button class="button reversed">Start the assistant</button></form>'
            '<a class="button alt2" href="/">Start page</a></div>',
        )

    async def start_if_stopped(self) -> bool:
        """Start the user's server if it is stopped. False after writing a page."""
        name, token = self.user_name, self.user_token
        try:
            model = await self.hub.user_model(name, token)
            if self.hub.server_state(model) == "stopped":
                await self.hub.start_server(name, token, self.conf.spawn_options)
        except HubError as e:
            self.page(
                "Could not start the OpenCode server",
                f"<p>JupyterHub refused to start the <code>{self.hub.server_name}</code> "
                f"server: {xhtml_escape(e.message)}</p>",
                502,
            )
            return False
        return True

    def pop_state_cookie(self, name: str) -> bytes | None:
        """The cookie's value (at most an hour old), and the cookie removed."""
        full, https = self._cookie(name)
        raw = self.get_secure_cookie(full, max_age_days=1 / 24)
        self.clear_cookie(full, path="/", secure=https, samesite="Lax")
        return raw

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
        if not same_origin(self.request):
            raise web.HTTPError(403, "cross-site request refused")

    def is_navigation(self) -> bool:
        return is_navigation(self.request)

    def write_json(self, data: dict, status: int = 200):
        self.set_status(status)
        self.set_header("Content-Type", "application/json")
        self.finish(json.dumps(data))

    def page(self, title: str, body: str, status: int = 200, refresh: bool = False):
        self.set_status(status)
        self.set_header("Content-Type", "text/html; charset=utf-8")
        self.set_header("Cache-Control", "no-store")
        # The router's own pages (not OpenCode's): never inside another site's
        # frame, and no URL (with a token in it) sent on as the referrer.
        # A callback page sits at a URL that can hold an unredeemed code (in
        # the query, or the fragment with response_mode=fragment): sandboxed,
        # it has an opaque origin, and the page that opened it cannot read it.
        sandbox = "sandbox allow-top-navigation-by-user-activation; " if self.callback_page else ""
        self.set_header("Content-Security-Policy", f"{sandbox}frame-ancestors 'none'")
        self.set_header("X-Frame-Options", "DENY")
        self.set_header("Referrer-Policy", "same-origin")
        script = START_FORM_SCRIPT + COPY_SCRIPT + (STARTING_SCRIPT if refresh else "")
        if status >= 400:
            body = f'<div class="boxed warn">{body}</div>'
        if self.app_mode:
            nav = app_nav(self.request.path, bool(self.settings["connections"]))
            return self.finish(
                render(APP_TEMPLATE, title, app_links(body), script, nav, self.scheme)
            )
        early = ""
        if self.request.method == "GET" and status < 400:
            early = app_redirect(self.request.path, self.scheme)
        self.finish(render(self.conf.page_template, title, body, script, early=early))

    def write_error(self, status_code, **kwargs):
        exc = kwargs.get("exc_info", (None, None))[1]
        reason = self._reason
        # Only an HTTPError's message is meant for the user, with its % args.
        if isinstance(exc, web.HTTPError) and exc.log_message:
            reason = exc.log_message % exc.args if exc.args else exc.log_message
        self.page(
            f"{status_code} {self._reason}",
            f"<p>{xhtml_escape(str(reason))}</p><p><a href='/'>Back to the start page</a></p>",
            status_code,
        )

    async def start_signin(self, next_url: str, attempt: int = 1):
        """Ask the user's server for an authorize URL and send the browser there."""
        try:
            reply = await self.hub.server_api(
                self.user_name,
                self.user_token,
                "/assistant/auth/start",
                method="POST",
                body={"user": self.user_name},
            )
        except HubError as e:
            return self.page(
                "Sign-in failed",
                f"<p>The OpenCode server could not start the sign-in: "
                f"{xhtml_escape(e.message)}</p>{TRY_AGAIN}",
                502,
            )
        url = reply["authorize_url"]
        extra = {}
        if attempt == 1:
            extra["prompt"] = "none"
        if self.conf.login_domain:
            extra["login_hint"] = f"{self.user_name}@{self.conf.login_domain}"
        if extra:
            url += "&" + urllib.parse.urlencode(extra)
        self.set_state_cookie(
            SIGNIN_COOKIE,
            json.dumps(
                {
                    "state": reply["state"],
                    "user": self.user_name,
                    "next": next_url,
                    "attempt": attempt,
                }
            ),
        )
        self.redirect(url)

    async def ensure_ready(self, next_url: str = "") -> bool:
        """Server running and (when required) signed in. Returns False after
        writing a page or a redirect. After Sign out, neither happens until
        "Sign in again" (signed_out_page). A stopped server is not started
        here, on a page load, but by the user's own POST (start_page)."""
        if self.signed_out_here():
            self.signed_out_page(next_url)
            return False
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
            self.start_page(next_url)
            return False
        if state != "running":
            self.page(
                "Starting OpenCode",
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
                        "<p>The OpenCode server is running but did not answer: "
                        f"{xhtml_escape(e.message)}</p><p>Reload in a moment.</p>",
                        502,
                        refresh=True,
                    )
                    return False
                if status.get("signin_required") and not status.get("signed_in"):
                    await self.start_signin(self.request.uri)
                    return False
                cache[cache_key] = time.monotonic() + self.conf.signin_cache_seconds
        return True

    # -- WebSocket ----------------------------------------------------------


class Health(PathOnlyLogs, web.RequestHandler):
    def get(self):
        self.set_header("Content-Type", "application/json")
        self.finish(json.dumps({"status": "ok", "version": __version__}))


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


class ServiceWorker(PathOnlyLogs, web.RequestHandler):
    def get(self):
        self.set_header("Content-Type", "application/javascript; charset=utf-8")
        self.set_header("Cache-Control", "no-store")
        self.finish(SERVICE_WORKER)


# OpenCode's web UI shows its touch composer bar (and keeps dialogs from
# scrolling) when the browser reports a device with only touch. A laptop's
# browser can go on reporting that after the laptop was used as a tablet, with
# its keyboard and touchpad back, and may then report no mouse or touchpad at
# all (Edge on a Surface). So the user chooses per browser, with a link from
# the Server page that ends in ?TOUCH_PARAM=hide, show or auto: the choice is
# kept in this host's localStorage and taken out of the address before OpenCode
# reads it. The script changes the answer to each of TOUCH_QUERIES:
#   hide: they never match; show: OpenCode's own answer;
#   auto (none kept): they match only while no device both points finely and
#   hovers (a mouse or touchpad; a pen alone does not count), and a browser
#   that cannot read that query keeps the original.
# The web UI up to 2.5 asks the first; 2.6 asks the other two, one at a time
# (initialPointer in its opencode-web snippet). Check them against every new
# OpenCode web UI build: if they change, this stops working.
TOUCH_QUERIES = ("(hover: none) and (pointer: coarse)", "(hover: none)", "(pointer: coarse)")
TOUCH_PARAM = "assistant-touch-bar"
TOUCH_FIX = """\
(() => {
  const QUERIES = %QUERIES%;
  const KEY = "assistant.touchBar";
  let setting = null;
  try { setting = localStorage.getItem(KEY); } catch (e) {}
  const url = new URL(location.href);
  const chosen = url.searchParams.get("%PARAM%");
  if (chosen !== null) {
    // This page follows the choice even if the browser will not keep it.
    setting = chosen === "hide" || chosen === "show" ? chosen : null;
    try {
      if (setting) localStorage.setItem(KEY, setting);
      else localStorage.removeItem(KEY);
    } catch (e) {}
    try {
      url.searchParams.delete("%PARAM%");
      history.replaceState(history.state, "", url);
    } catch (e) {}
  }
  if (setting === "show") return;
  const match = window.matchMedia.bind(window);
  const desk = " and (not ((any-pointer: fine) and (any-hover: hover)))";
  if (setting !== "hide" && match(QUERIES[0] + desk).media === "not all") return;
  window.matchMedia = (query) => {
    const q = String(query).trim();
    if (!QUERIES.includes(q)) return match(query);
    return match(setting === "hide" ? "not all" : q + desk);
  };
})();
""".replace("%QUERIES%", json.dumps(list(TOUCH_QUERIES))).replace("%PARAM%", TOUCH_PARAM)
TOUCH_FIX_PATH = "/_assistant/touch-fix.js"
TOUCH_FIX_TAG = f'<script src="{TOUCH_FIX_PATH}"></script>'.encode()


class TouchFix(PathOnlyLogs, web.RequestHandler):
    """TOUCH_FIX, which OpenCode.http adds to every page load of the web UI."""

    def get(self):
        self.set_header("Content-Type", "application/javascript; charset=utf-8")
        self.set_header("Cache-Control", "no-store")
        self.finish(TOUCH_FIX)


def local_path(url: str) -> str:
    """`url` if it is a path on this host, else `/`."""
    if not url.startswith("/") or url.startswith("//") or "\\" in url:
        return "/"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in url):
        return "/"
    return url


class Reserved(Base):
    """Any other path under /_assistant/. It must never reach OpenCode: a
    provider may send a code to a path below a registered callback URL
    (Slack does), so it is answered here, as a sandboxed callback page."""

    callback_page = True

    async def prepare(self):
        raise web.HTTPError(404)


class OAuthCallback(PathOnlyLogs, HubOAuthCallbackHandler):
    async def prepare(self):
        # As in Base.prepare: no WebSocket (and so no ?token=), and the Hub
        # asked without blocking the router's event loop.
        if self.request.headers.get("Sec-Fetch-Mode", "").lower() == "websocket":
            raise web.HTTPError(400, "no WebSocket here")
        await self.hub_auth.get_user(self, sync=False)

    # JupyterHub keeps the request URI as the place to return to after the Hub
    # sign-in, so a link to //other.host/ would end on another site.
    def redirect(self, url, *args, **kwargs):
        super().redirect(local_path(url), *args, **kwargs)


class Logout(Base):
    @web.authenticated
    def get(self):
        # A link (or a cross-site page) only gets the question: signing out
        # disconnects every connection, so it is a POST, which
        # check_xsrf_cookie limits to this origin.
        self.page(
            "Sign out",
            "<p>Sign out of the assistant and disconnect GitHub, Slack and Microsoft 365? "
            "OpenCode stops, and anything it is running.</p>"
            '<div class="actions"><form method="post" action="/_assistant/logout">'
            '<button class="button alt2">Sign out</button></form>'
            '<a class="button" href="/">Start page</a></div>',
        )

    @web.authenticated
    async def post(self):
        failed = ""
        stopped = ", and OpenCode stopped"
        # Sign the user out of the assistant on their server too (the holder
        # forgets the refresh token and empties the token files), then drop
        # this service's cookies. Connections (GitHub, Slack, Microsoft 365) are
        # signed out with it even when there is no sign-in.
        # From now on (and again once the server is signed out), what the web
        # UI host holds or mints is refused.
        self.settings["signed_out"][self.user_name] = time.time()
        self.end_open_requests()
        # Always: the server also stops OpenCode, with or without a sign-in.
        try:
            await self.hub.server_api(
                self.user_name,
                self.user_token,
                "/assistant/auth/logout",
                method="POST",
                limited=False,
                # It revokes every connection in turn.
                timeout=HOLDER_TIMEOUT + BROKER_CALL_TIMEOUT * len(self.settings["connections"]),
            )
        except HubError as e:
            app_log.warning("assistant logout on the server failed: %r", e.message)
            stopped = ""
            failed = (
                "<p>The OpenCode server could not be signed out "
                f"(<code>{xhtml_escape(e.message)}</code>), so OpenCode, its tokens "
                "and connections may still be there until it stops. Stop it on the "
                "<a href='/_assistant/server'>Server page</a>.</p>"
            )
        cache = self.settings["signin_cache"]
        for key in [k for k in cache if k[0] == self.user_name]:
            cache.pop(key, None)
        self.hub_auth.clear_cookie(self)
        self.pop_state_cookie(SIGNIN_COOKIE)
        for provider in self.settings["connections"]:
            self.pop_state_cookie(f"assistant-{provider}")
        full, https = self._cookie(SIGNED_OUT_COOKIE)
        self.set_secure_cookie(
            full,
            "1",
            expires_days=SIGNED_OUT_DAYS,
            httponly=True,
            secure=https,
            samesite="Lax",
            path="/",
        )
        # The web UI's session (another host name) is refused from now on, and
        # what it still has open (WebSockets, event streams) is closed.
        self.settings["signed_out"][self.user_name] = time.time()
        self.end_open_requests()
        hub_logout = self.conf.hub_url.rstrip("/") + "/hub/logout"
        self.page(
            "Signed out",
            f"<p>Signed out of the assistant{stopped}. The OpenCode server keeps "
            "running; the assistant asks before signing you in again. To end the "
            "server, its tokens and connections, Stop it on the "
            "<a href='/_assistant/server'>Server page</a>.</p>"
            + failed
            + f'<p><a class="button" href="{hub_logout}">Sign out of JupyterHub too</a>'
            '<a class="button alt2" href="/">Start page</a></p>',
        )


class Open(Base):
    """The way into the OpenCode web UI: the server running and signed in,
    then the UI on the user's own host name, at `next` (a path there)."""

    @web.authenticated
    async def get(self):
        arrived = time.time()
        next_url = local_path(self.get_argument("next", "/"))
        if len(next_url) > NEXT_MAX:
            next_url = "/"
        if self.signed_out_here():
            return self.signed_out_page(next_url)
        bind = self.get_argument("bind", "")
        ui_url = user_ui_url(self.settings, self.user_name)
        if not re.fullmatch(r"[0-9a-f]{64}", bind) or self.get_argument("at", "") != ui_label(
            self.settings["cookie_secret"], self.user_name
        ):
            # Every hand-off starts on the user's own web UI host name, which
            # binds it to this browser (see Enter).
            query = urllib.parse.urlencode({"next": next_url})
            return self.redirect(f"{ui_url}/_assistant/enter?{query}")
        if await self.ensure_ready(next_url):
            # The web UI is on a host name of its own, which sees none of this
            # host's cookies: a one-time ticket in the URL hands the session
            # over (see Enter).
            tickets = self.settings["tickets"]
            now = time.monotonic()
            for old in [t for t, entry in tickets.items() if entry[3] < now]:
                del tickets[old]
            mine = sorted(
                (entry[3], t) for t, entry in tickets.items() if entry[0] == self.user_name
            )
            for _, old in mine[: max(0, len(mine) - TICKETS_PER_USER + 1)]:
                del tickets[old]
            ticket = secrets.token_urlsafe(32)
            expires = now + TICKET_SECONDS
            tickets[ticket] = (
                self.user_name,
                self.user_token,
                next_url,
                expires,
                bind,
                arrived,
            )
            self.redirect(f"{ui_url}/_assistant/enter?ticket={ticket}")


class SignIn(Base):
    """The start page's Sign in: the same steps as Open, then the landing page,
    where the user picks a profile before OpenCode starts."""

    @web.authenticated
    async def get(self):
        if await self.ensure_ready():
            self.redirect("/")

    async def post(self):
        """Start the assistant, or sign in again after Sign out (a same-origin
        form POST): the server is started if it is stopped, then the page
        load carries on as Sign in or Open. Without a Hub session (a page left
        open past it) the Hub sign-in comes first, then the Start button."""
        if self.current_user is None:
            return self.redirect("/_assistant/signin")
        self.settings["signin_again"][self.user_name] = time.time()
        full, https = self._cookie(SIGNED_OUT_COOKIE)
        self.clear_cookie(full, path="/", secure=https, samesite="Lax")
        if not await self.start_if_stopped():
            return
        next_url = self.get_body_argument("next", "")
        if next_url:
            query = urllib.parse.urlencode({"next": local_path(next_url)})
            return self.redirect(f"{OPEN_URL}?{query}")
        self.redirect("/_assistant/signin")


class Project(Base):
    """The landing page's choice of the profile the sandbox starts with."""

    @web.authenticated
    async def post(self):
        try:
            await self.hub.server_api(
                self.user_name,
                self.user_token,
                "/assistant/project",
                method="POST",
                body={"profile": self.get_body_argument("profile", "")},
            )
        except HubError as e:
            return self.page(
                "Profile not changed",
                f"<p>{xhtml_escape(e.message)}</p><p><a class='button' href='/'>Back</a></p>",
                400,
            )
        self.redirect("/")


async def server_json(handler, path: str, timeout: float):
    """The user's own server's answer at `path`, None when it fails."""
    try:
        return await handler.hub.server_api(
            handler.user_name, handler.user_token, path, timeout=timeout
        )
    except HubError:
        return None


class ServerPage(Base):
    """The user's own assistant server: its state, Start, Stop and Delete.
    The server is always the signed-in user's; nothing in the request names it."""

    @web.authenticated
    async def get(self):
        try:
            model = await self.hub.user_model(self.user_name, self.user_token, include_stopped=True)
        except HubError as e:
            return self.page(
                "JupyterHub unavailable",
                f"<p>Could not reach JupyterHub: {xhtml_escape(e.message)}</p>",
                502,
            )
        state = self.hub.server_state(model)
        status, usage = {}, None
        if state == "running":
            # Only for the versions and the usage: a server that hangs must
            # not hold up Stop and Delete. One after the other: both wait for
            # the server's token holder, which answers one request at a time,
            # and a slow gateway must not push the versions past their timeout.
            status = await server_json(self, "/assistant/status", VERSION_TIMEOUT)
            usage = await server_json(self, "/assistant/usage", USAGE_TIMEOUT)
        # An empty or odd answer counts as no versions and no usage, not as an
        # error page.
        status = status if isinstance(status, dict) else {}
        usage = usage if isinstance(usage, dict) else None
        opencode = status.get("opencode")
        versions = [
            ("Assistant", __version__),
            ("OpenCode server", status.get("version")),
            ("OpenCode", opencode.get("version") if isinstance(opencode, dict) else None),
        ]
        self.page(
            "OpenCode server",
            server_page(
                state,
                self.hub.server_model(model),
                versions=versions,
                opencode=opencode if isinstance(opencode, dict) else None,
                usage=usage,
                touch_bar=f"{user_ui_url(self.settings, self.user_name)}/?{TOUCH_PARAM}=",
            ),
            refresh=state.startswith("pending"),
        )

    @web.authenticated
    async def post(self):
        what = self.get_body_argument("action", "")
        name, token = self.user_name, self.user_token
        try:
            if what == "start":
                await self.hub.start_server(name, token, self.conf.spawn_options)
            elif what in ("stop", "delete"):
                await self.hub.stop_server(name, token, remove=what == "delete")
                cache = self.settings["signin_cache"]
                for key in [k for k in cache if k[0] == name]:
                    cache.pop(key, None)
            else:
                raise web.HTTPError(400, "unknown action")
        except HubError as e:
            sign_out = "/_assistant/logout"
            if e.status == 403:
                # Access granted after the Hub sign-in reaches the Hub only at
                # the next Hub sign-in; signing out of the assistant keeps it.
                sign_out = self.conf.hub_url.rstrip("/") + "/hub/logout"
                detail = (
                    "JupyterHub did not allow this. Please sign out of JupyterHub and "
                    "sign in again, then try once more. If that does not help, ask "
                    "your support team for help."
                )
            else:
                detail = f"JupyterHub refused: {xhtml_escape(e.message)}"
            return self.page(
                "Server not changed",
                f"<p>{detail}</p><p><a class='button' href='/_assistant/server'>Back</a>"
                f"<a class='button alt2' href='{xhtml_escape(sign_out)}'>Sign out</a></p>",
                e.status if e.status in (400, 403) else 502,
            )
        self.redirect("/_assistant/server")


class HubHome(PathOnlyLogs, web.RequestHandler):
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
    callback_page = True
    """Entra sends the browser back here with the code; the code is handed to
    the user's server, which holds the PKCE verifier and redeems it."""

    @web.authenticated
    async def get(self):
        raw = self.pop_state_cookie(SIGNIN_COOKIE)
        if self.signed_out_here():  # a sign-in still under way at Sign out
            # Asked on an ordinary page (this one is sandboxed), without the code.
            return self.redirect("/_assistant/signin")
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
        next_url = local_path(pending.get("next") or "/")

        error = self.get_argument("error", "")
        if error:
            description = self.get_argument("error_description", error)
            if error in INTERACTION_ERRORS and pending.get("attempt", 1) == 1:
                # The silent attempt failed (no Entra session, or it expired):
                # once more, letting Entra prompt.
                return await self.start_signin(next_url, attempt=2)
            app_log.warning(
                "entra sign-in failed for %s: %r %r", self.user_name, error, description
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
                timeout=HOLDER_TIMEOUT,
            )
        except HubError as e:
            # The server answers 400 with the holder's error in the body.
            detail = e.message
            try:
                detail = json.loads(detail)
                detail = f"{detail.get('error')}: {detail.get('detail', '')}"
            except (ValueError, AttributeError):
                pass
            app_log.warning("entra sign-in finish failed for %s: %r", self.user_name, detail)
            return self.page(
                "Sign-in failed",
                f"<p>The OpenCode server could not complete the sign-in: "
                f"<code>{xhtml_escape(str(detail))}</code></p>{TRY_AGAIN}",
                400,
            )
        # The next page load asks the server once more and then caches under
        # the (user, server start) key; a positive entry is not made here
        # because the callback does not know which server it was for.
        app_log.info(
            "entra sign-in complete for %s as %r",
            self.user_name,
            (result or {}).get("account", {}).get("username"),
        )
        self.redirect(next_url)


class Landing(Base):
    """Every other path on the router's host name, where nothing is
    OpenCode's: / is the landing page, and a page load of any other path (an
    old link into the web UI) goes to the web UI through Open."""

    async def prepare(self):
        await super().prepare()
        if self.request.headers.get("Service-Worker", "").lower() == "script":
            raise web.HTTPError(403, "not a service worker")
        if self.current_user is None:
            if self.is_landing():
                return self.page("NSLS-II Assistant", landing_public())
            if self.is_navigation():
                self.redirect(self.get_login_url())
                return
            raise web.HTTPError(403, "not signed in to JupyterHub")

    def is_landing(self) -> bool:
        return (
            self.path_args[0] == ""
            and self.is_navigation()
            and self.get_argument("assistant", "") != "open"
        )

    async def get(self, path):
        if self.is_landing():
            return await self.landing()
        if not self.is_navigation():
            raise web.HTTPError(404)
        query = without_token(self.request.query) if path else ""
        target = "/" + path + ("?" + query if query else "")
        self.redirect(OPEN_URL + "?" + urllib.parse.urlencode({"next": target}))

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
                    app_log.warning("status of the server of %s: %r", name, e.message)
        except HubError as e:
            return self.page(
                "JupyterHub unavailable",
                f"<p>Could not reach JupyterHub: {xhtml_escape(e.message)}</p>",
                502,
            )
        self.page(
            "NSLS-II Assistant",
            landing_user(name, state, status, self.settings["connections"], self.app_mode),
            refresh=state.startswith("pending"),
        )


class AppHome(Landing):
    """/_assistant/app/: the start page in the app window's template."""

    async def prepare(self):
        await Base.prepare(self)

    @web.authenticated
    async def get(self):
        await self.landing()


def ui_cookie(request, base: str = UI_COOKIE) -> tuple[str, bool]:
    https = request.protocol == "https"
    return (f"__Host-{base}" if https else base), https


class Enter(PathOnlyLogs, web.RequestHandler):
    """/_assistant/enter on the user's web UI host name, the two ends of a
    hand-off. Without a ticket: a nonce in a short-lived cookie here, then
    Open on the router's host name with the nonce's hash and this host's
    label. With a ticket (from Open): the ticket becomes a session (its id in
    this host's cookie), but only on the ticket user's own host name and in
    the browser that holds the matching nonce, so nobody can hand their own
    session to someone else's browser. The 302s mean no page ever has the
    ticket in its address."""

    def get(self):
        conf = self.settings["assistant"]
        nonce_name, https = ui_cookie(self.request, UI_NONCE_COOKIE)
        ticket = self.get_argument("ticket", "")
        if not ticket:
            nonce = secrets.token_urlsafe(32)
            self.set_secure_cookie(
                nonce_name,
                nonce,
                expires_days=None,
                httponly=True,
                secure=https,
                samesite="Lax",
                path="/",
            )
            query = urllib.parse.urlencode(
                {
                    "next": local_path(self.get_argument("next", "/")),
                    "bind": hashlib.sha256(nonce.encode()).hexdigest(),
                    # Open sends the browser on to the user's own host name
                    # when this is not it.
                    "at": host_label(self.request),
                }
            )
            return self.redirect(f"{conf.public_url}{OPEN_URL}?{query}")
        entry = self.settings["tickets"].pop(ticket, None)
        # A hand-off takes seconds; the nonce is good for ten minutes.
        raw = self.get_secure_cookie(nonce_name, max_age_days=10 / 1440)
        self.clear_cookie(nonce_name, path="/", secure=https, samesite="Lax")
        if (
            entry is None
            or entry[3] < time.monotonic()
            or raw is None
            or not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), entry[4])
            or host_label(self.request) != ui_label(self.settings["cookie_secret"], entry[0])
        ):
            return self.redirect(f"{conf.public_url}/")
        user, token, next_url, _, _, minted = entry
        name, _ = ui_cookie(self.request)
        # The browser gets only an id; the Hub token stays here. Dated from the
        # ticket, so a Sign out after it was minted counts.
        sessions = self.settings["sessions"]
        # This browser's earlier session here is replaced, not kept beside it.
        earlier = self.get_secure_cookie(name, max_age_days=UI_SESSION_DAYS)
        if earlier:
            sessions.pop(earlier.decode(), None)
        expired = time.time() - UI_SESSION_DAYS * 86400
        for old in [sid for sid, e in sessions.items() if e[2] < expired]:
            del sessions[old]
        mine = sorted((e[2], sid) for sid, e in sessions.items() if e[0] == user)
        for _, old in mine[: max(0, len(mine) - SESSIONS_PER_USER + 1)]:
            del sessions[old]
        sid = secrets.token_urlsafe(32)
        sessions[sid] = (user, token, minted)
        self.set_secure_cookie(
            name,
            sid,
            expires_days=None,
            httponly=True,
            secure=https,
            samesite="Lax",
            path="/",
        )
        self.set_header("Referrer-Policy", "no-referrer")
        # Each session starts with nothing the browser kept for this host name
        # (web UI replies are no-store but for the assets, which the router
        # marks itself; this also drops a copy kept for an earlier session).
        self.set_header("Clear-Site-Data", '"cache"')
        self.redirect(next_url)


class UiHome(PathOnlyLogs, web.RequestHandler):
    """The --ui-url host name itself, where no web UI runs (each user has a
    host name of their own below it): a page load goes to Open, which sends
    the browser on to the user's own."""

    def get(self, path):
        if not is_navigation(self.request):
            raise web.HTTPError(404)
        # Left by versions that served every user's web UI here: their session
        # cookie (which held the Hub token) and the storage they shared.
        for base in (UI_COOKIE, UI_NONCE_COOKIE):
            cookie, https = ui_cookie(self.request, base)
            self.clear_cookie(cookie, path="/", secure=https, samesite="Lax")
        self.set_header("Clear-Site-Data", '"storage"')
        query = without_token(self.request.query)
        next_url = local_path("/" + path + ("?" + query if query else ""))
        conf = self.settings["assistant"]
        self.redirect(f"{conf.public_url}{OPEN_URL}?" + urllib.parse.urlencode({"next": next_url}))


class NotHere(PathOnlyLogs, web.RequestHandler):
    """Any other name below --ui-url's host name: neither a user's web UI nor
    the router's pages."""

    def prepare(self):
        raise web.HTTPError(404)


@web.stream_request_body
class OpenCode(PathOnlyLogs, websocket.WebSocketHandler):
    """The OpenCode web UI, HTTP and WebSocket, on the user's own host name. A
    request is the user's only with this host's session cookie (from Enter),
    the session's Hub token still valid and the user not signed out of the
    assistant since; a page load without one goes back to Open on the
    router's host name.

    prepare() runs as soon as the headers are in (stream_request_body), so a
    body is read only once the request is signed in, counted and its size
    reserved (hold_body); every other handler gets the server's small limit."""

    @property
    def conf(self):
        return self.settings["assistant"]

    @property
    def hub(self):
        return self.settings["hub"]

    def back_to_open(self):
        query = without_token(self.request.query)
        target = self.request.path + ("?" + query if query else "")
        self.redirect("/_assistant/enter?" + urllib.parse.urlencode({"next": target}))

    async def session(self) -> tuple[str, str] | None:
        name, _ = ui_cookie(self.request)
        sid = self.get_secure_cookie(name, max_age_days=UI_SESSION_DAYS)
        entry = self.settings["sessions"].get(sid.decode()) if sid else None
        if entry is None:
            return None
        user, token, at = entry
        # Only on the user's own host name (the cookie is this host's only).
        if host_label(self.request) != ui_label(self.settings["cookie_secret"], user):
            return None
        # Minted before a Sign out, or before this router started: refused.
        if at <= max(self.settings["signed_out"].get(user, 0), self.settings["started"]):
            return None
        hub_auth = self.settings["hub_auth"]
        model = await hub_auth.user_for_token(token, sync=False)
        if not model or model.get("name") != user:
            return None
        if at <= self.settings["signed_out"].get(user, 0):  # signed out meanwhile
            return None
        if not hub_auth.check_scopes(hub_auth.access_scopes, model):
            return None
        return user, token

    async def prepare(self):
        # Only /sw.js (which removes itself) may become a service worker.
        if self.request.headers.get("Service-Worker", "").lower() == "script":
            raise web.HTTPError(403, "not a service worker")
        session = await self.session()
        if session is None:
            if self.request.method == "GET" and is_navigation(self.request):
                return self.back_to_open()
            raise web.HTTPError(403, "no session: open the assistant from its start page")
        self.user_name, self.user_token = session
        # Kept until it ends, so Sign out can close it (end()), and counted:
        # one user's open requests and WebSockets are limited.
        mine = self.settings["open_requests"].setdefault(self.user_name, set())
        get = self.request.method == "GET"
        self.is_websocket = get and self.request.headers.get("Upgrade", "").lower() == "websocket"
        self.is_asset = get and not self.is_websocket and self.request.path.startswith(ASSET_PREFIX)
        self.kind = "websocket" if self.is_websocket else "asset" if self.is_asset else "request"
        limit = {
            "websocket": WEBSOCKETS_PER_USER,
            "asset": ASSETS_PER_USER,
            "request": REQUESTS_PER_USER,
        }[self.kind]
        if sum(1 for h in mine if h.kind == self.kind) >= limit:
            raise web.HTTPError(429, "too many open connections")
        mine.add(self)
        if self.request.method not in ("GET", "HEAD", "OPTIONS") and not same_origin(self.request):
            raise web.HTTPError(403, "cross-site request refused")
        # The session cookie (SameSite=Lax) also rides on a sibling host's
        # subresource requests: only a page load may come from elsewhere.
        site = self.request.headers.get("Sec-Fetch-Site")
        if site not in (None, "same-origin", "none") and not is_navigation(self.request):
            raise web.HTTPError(403, "cross-site request refused")
        self.hold_body()

    body_held = 0
    reading = False
    chunks: list[bytes] | tuple = ()

    def hold_body(self):
        headers = self.request.headers
        if "Transfer-Encoding" in headers:
            raise web.HTTPError(411, "a request body needs a Content-Length")
        value = headers.get("Content-Length", "0")
        if not (value.isascii() and value.isdigit()):
            raise web.HTTPError(400, "bad Content-Length")
        size = int(value)
        if size > self.settings["max_body_size"]:
            raise web.HTTPError(413, "request body too large")
        if size:
            held = self.settings["bodies_held"]
            if held.get(self.user_name, 0) + size > BODY_PER_USER:
                raise web.HTTPError(429, "too many uploads at once")
            if sum(held.values()) + size > BODY_TOTAL:
                raise web.HTTPError(503, "too many uploads at once, try again later")
            held[self.user_name] = held.get(self.user_name, 0) + size
            self.body_held = size
        self.chunks = []
        self.reading = True
        self.request.connection.set_max_body_size(size)

    def data_received(self, chunk: bytes):
        # Also called for the body of a request refused in prepare (up to the
        # server's small limit), which is dropped.
        if self.reading:
            self.chunks.append(chunk)

    def on_connection_close(self):
        # WebSocketHandler's own does not end the body Tornado waits for
        # (stream_request_body), which would then wait for ever.
        web.RequestHandler.on_connection_close(self)
        super().on_connection_close()

    async def ready(self) -> bool:
        """Server running and (when required) signed in, asked without side
        effects; Open on the router's host name does the rest."""
        name, token = self.user_name, self.user_token
        try:
            model = await self.hub.user_model(name, token)
        except HubError:
            return False
        if self.hub.server_state(model) != "running":
            return False
        if not self.conf.signin:
            return True
        cache = self.settings["signin_cache"]
        cache_key = (name, self.hub.server_started(model))
        if cache.get(cache_key, 0) >= time.monotonic():
            return True
        try:
            status = await self.hub.server_api(name, token, "/assistant/status")
        except HubError:
            return False
        if status.get("signin_required") and not status.get("signed_in"):
            return False
        cache[cache_key] = time.monotonic() + self.conf.signin_cache_seconds
        return True

    def compute_etag(self):
        # Tornado would otherwise add its own ETag at finish() and answer the
        # browser's If-None-Match with a 304: a reply is always sent whole.
        return None

    def target(self, path: str) -> str:
        return self.hub.server_url(self.user_name, opencode_path(path, self.request.query))

    def check_origin(self, origin):
        parsed = urllib.parse.urlparse(origin)
        return parsed.netloc == self.request.host and parsed.scheme == self.request.protocol

    async def get(self, path):
        self.reading = False
        if self.request.headers.get("Upgrade", "").lower() == "websocket":
            self.target(path)  # a bad path is a plain 400, before the upgrade
            if self.ended or getattr(self, "_on_close_called", False):
                self.forget()  # the browser left (or Sign out) while prepare waited
                raise web.HTTPError(400, "closed")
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

    async def http(self, path: str):
        self.reading = False
        body, self.chunks = b"".join(self.chunks), []
        page_load = self.request.method == "GET" and is_navigation(self.request)
        if page_load and not await self.ready():
            return self.back_to_open()
        url = self.target(path)
        try:
            host = await self.hub.server_host(self.user_name, self.user_token)
        except HubError as e:
            raise web.HTTPError(502, f"hub: {e.message}") from None
        if self.ended:  # Sign out while ready() or the Hub waited
            raise web.HTTPError(403, "signed out")
        await proxy_http(
            self,
            url,
            self.user_token,
            body=body,
            validate_cert=self.conf.validate_cert,
            timeout=ASSET_TIMEOUT if self.is_asset else 24 * 3600,
            cache=self.is_asset,
            inject=TOUCH_FIX_TAG if page_load else None,
            host=host,
        )

    def select_subprotocol(self, subprotocols):
        self._subprotocols = subprotocols or None
        return subprotocols[0] if subprotocols else None

    async def open(self, path):
        self.relay = WebSocketRelay(self)
        try:
            url = self.target(path).replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        except Exception:
            self.forget()
            raise
        try:
            await self.relay.connect(
                url,
                self.user_token,
                getattr(self, "_subprotocols", None),
                validate_cert=self.conf.validate_cert,
                host=await self.hub.server_host(self.user_name, self.user_token),
            )
        except Exception as e:  # noqa: BLE001
            app_log.warning("websocket to %r failed: %r", urllib.parse.urlsplit(url).path, str(e))
            self.close(code=1011, reason="upstream unavailable")
            return
        if self.ended:  # Sign out while the relay connected
            self.relay.close()
            self.close(code=1008, reason="signed out")

    def on_message(self, message):
        self.relay.send(message)

    def on_close(self):
        # Tornado calls this for a plain HTTP request too when the browser
        # goes; that one is forgotten by on_finish, once the proxying is over.
        if hasattr(self, "relay"):
            self.relay.close()
        if getattr(self, "is_websocket", False) and self.get_status() == 101:
            self.forget()
        elif self.reading:
            # Gone before the whole body was in: no method runs and nothing is
            # finished, so it is forgotten here.
            self.forget()

    def on_finish(self):
        # Tornado also finishes the request when it accepts a WebSocket (101),
        # which stays open until on_close; a refused handshake ends here.
        if not (getattr(self, "is_websocket", False) and self.get_status() == 101):
            self.forget()

    def forget(self):
        requests = self.settings["open_requests"].get(getattr(self, "user_name", None))
        if requests is not None:
            requests.discard(self)
        self.chunks = []
        if self.body_held:
            held = self.settings["bodies_held"]
            left = held.get(self.user_name, 0) - self.body_held
            if left > 0:
                held[self.user_name] = left
            else:
                held.pop(self.user_name, None)
            self.body_held = 0

    ended = False

    def end(self):
        """Close this request now (a WebSocket with its upstream relay, or a
        streamed reply); one still waiting sees `ended` after its await."""
        self.ended = True
        if getattr(self, "relay", None) is not None:
            self.relay.close()
        if self.ws_connection is not None:
            self.close(code=1008, reason="signed out")
        elif self.request.connection is not None:
            self.request.connection.close()

    def on_ws_connection_close(self, close_code=None, close_reason=None):
        # Tornado calls on_close only once, possibly before open() ran (the
        # browser left during the handshake): the relay and the bookkeeping
        # are cleaned up here as well.
        super().on_ws_connection_close(close_code, close_reason)
        if getattr(self, "relay", None) is not None:
            self.relay.close()
        self.forget()


STARTING_SCRIPT = """
<script>
(function () {
  var quotes = %QUOTES%;
  var started = Date.now();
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
    setInterval(function () { quote.textContent = next(); }, 8000);
  }
  // The steps (the Hub's own states: starting, then running), marked for
  // screen readers too; a change of phase is announced in the status line.
  var steps = ['start', 'open'], phase = 'start';
  var msg = document.getElementById('msg');
  function say(text) { if (msg && msg.textContent !== text) { msg.textContent = text; } }
  function at(step) {
    var reached = steps.indexOf(step);
    steps.forEach(function (name, i) {
      var li = document.getElementById('step-' + name);
      if (!li) { return; }
      li.className = i < reached ? 'done' : (i === reached ? 'now' : '');
      if (i === reached) { li.setAttribute('aria-current', 'step'); }
      else { li.removeAttribute('aria-current'); }
    });
    phase = step;
  }
  function poll() {
    fetch('/_assistant/status', {credentials: 'same-origin'})
      .then(function (r) { return r.json(); })
      .then(function (s) {
      // running: open the assistant; stopped (a server that was stopping when
      // the page was made): reload, which offers Start.
      if (s.server === 'running') {
        if (phase !== 'open') { at('open'); say('OpenCode is ready; opening the assistant.'); }
        location.reload();
        return;
      }
      if (s.server === 'stopped') {
        location.reload();
        return;
      }
      if (s.server === 'pending:stop') {
        say('The previous server is still stopping; you can start it again once it has.');
      } else if (s.server === 'pending:spawn' && Date.now() - started > 300000) {
        say('This is taking longer than usual: the cluster is busy, and the request ' +
            'is still in the queue.');
      }
      setTimeout(poll, 2000);
    }).catch(function () { setTimeout(poll, 5000); });
  }
  setTimeout(poll, 2000);
})();
</script>
""".replace("%QUOTES%", json.dumps(QUOTES))
