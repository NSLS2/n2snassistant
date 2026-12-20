"""Forwarding HTTP (buffered or streamed, so server-sent events work) and
WebSockets to the user's server through the Hub proxy, with the user's token.

Modelled on jupyter-server-proxy's ProxyHandler, reduced to what the router
needs: the target is always `{proxy_url}/user/<name>/<server>/opencode<path>`.
"""

from __future__ import annotations

import re

from tornado import httpclient, httputil, iostream, web, websocket
from tornado.simple_httpclient import SimpleAsyncHTTPClient

from ..urls import response_header, without_token_url

HOP_BY_HOP = {
    "proxy-connection",
    "keep-alive",
    "transfer-encoding",
    "te",  # codespell:ignore te
    "connection",
    "trailer",
    "upgrade",
    "proxy-authorization",
    "proxy-authenticate",
}

# Replies are relayed as they come; this is a ceiling, not a target.
MAX_BODY = 1 << 31

# The largest page held to add the router's script to (`inject`); a larger one
# is relayed as it is.
INJECT_MAX = 1 << 20

# Caching headers from upstream are replaced: every reply is "no-store", so
# nothing the backend sent outlives the session it was sent in.
CACHE_HEADERS = {"cache-control", "expires", "age", "etag", "last-modified", "pragma"}
# Conditional requests are not passed on: a 304 would let the browser reuse a
# copy stored before.
CONDITIONAL_HEADERS = {"if-none-match", "if-modified-since", "if-range"}
# What the router itself sends for a page asset (`cache`): the file names carry a
# hash of the content, so the browser may keep one until the next session starts
# (Enter clears the browser's cache). Never for another path or status.
ASSET_CACHE = "private, max-age=31536000, immutable"
# Permanent redirects are remembered by the browser; temporary ones are not.
TEMPORARY = {301: 302, 308: 307}
# Unsent WebSocket bytes allowed per direction (one larger message still passes),
# and the largest message taken from the backend.
PENDING_MAX = 16 << 20
# The same for every WebSocket of every user together: past it, the relay that
# would add more is closed (1013, try again later).
PENDING_TOTAL_MAX = 256 << 20
FRAME_COST = 1024
# Bytes unsent now, over all relays of the router, and by user: one user may
# use twice the per-relay limit, so no single user can take the router-wide
# budget from the others.
totals = {"pending": 0}
by_user: dict[str, int] = {}


def take(user: str, size: int) -> bool:
    """Count `size` unsent bytes for `user`, if both budgets allow it."""
    mine = by_user.get(user, 0)
    if totals["pending"] + size > PENDING_TOTAL_MAX or mine + size > 2 * PENDING_MAX:
        return False
    totals["pending"] += size
    by_user[user] = mine + size
    return True


def give(user: str, size: int) -> None:
    totals["pending"] -= size
    left = by_user.get(user, 0) - size
    if left > 0:
        by_user[user] = left
    else:
        by_user.pop(user, None)


class _Stream:
    """Collects the backend's status line and headers, relays the body."""

    def __init__(
        self, handler: web.RequestHandler, cache: bool = False, inject: bytes | None = None
    ):
        self.handler = handler
        self.cache = cache
        self.inject = inject
        # The page's body, while it is held to add `inject` to it.
        self.held: list[bytes] | None = None
        self.held_size = 0
        self.gone = False
        self.started = False
        self.status = 200
        self.reason = ""
        self.headers = httputil.HTTPHeaders()

    def header_cb(self, line: str):
        line = line.rstrip("\r\n")
        if not self.started:
            start = httputil.parse_response_start_line(line)
            self.status, self.reason = start.code, start.reason
            self.started = True
        elif line:
            self.headers.parse_line(line)
        elif (
            self.inject
            and self.status == 200
            and self.headers.get("Content-Type", "").split(";")[0].strip().lower() == "text/html"
            and "Content-Encoding" not in self.headers
        ):
            self.held = []

    def flush_headers(self):
        h = self.handler
        if self.status == 304:
            # Never asked for (no conditional request is passed on): the
            # browser would reuse a copy it kept.
            self.status, self.reason = 502, ""
        status = TEMPORARY.get(self.status)
        h.set_status(status or self.status, None if status else self.reason or None)
        h.clear_header("Content-Type")
        h.clear_header("Server")
        for name, value in self.headers.get_all():
            # A header from upstream (code in the sandbox) must not act on the
            # router's own cookies and pages (urls.DROPPED_RESPONSE_HEADERS).
            lower = name.lower()
            if lower in HOP_BY_HOP or lower == "content-length" or lower in CACHE_HEADERS:
                continue
            value = response_header(name, value)
            if value is not None:
                h.set_header(name, value)
        if self.cache and self.status == 200:
            h.set_header("Cache-Control", ASSET_CACHE)
            # A copy is reused only by the session whose cookie fetched it (a
            # fetch of an earlier session that ends after Enter cleared the cache
            # cannot serve a new one), and never for a service worker script,
            # which the router refuses (OpenCode.prepare): a cached copy
            # registered with updateViaCache "all" would not reach it.
            vary = [v.strip() for line in self.headers.get_list("Vary") for v in line.split(",")]
            vary = [v for v in vary if v]
            if "*" in vary:
                vary = ["*"]
            else:
                have = {v.lower() for v in vary}
                vary += [v for v in ("Cookie", "Service-Worker") if v.lower() not in have]
            h.set_header("Vary", ", ".join(vary))
        else:
            h.set_header("Cache-Control", "no-store")

    def body_cb(self, chunk: bytes):
        if self.held is not None:
            self.held.append(chunk)
            self.held_size += len(chunk)
            if self.held_size <= INJECT_MAX:
                return None
            chunk, self.held = b"".join(self.held), None
        if not getattr(self, "_headers_sent", False):
            self.flush_headers()
            self._headers_sent = True
        self.handler.write(chunk)
        return self._flushed(self.handler.flush())

    async def _flushed(self, written):
        """The client waits for this before it reads more, so the backend is read
        only as fast as the browser takes the data (Tornado 6.6 and later await
        a streaming callback). A browser that has gone ends the request to the
        backend too; HTTPInputError is the one error Tornado closes the
        connection for without logging a traceback."""
        try:
            await written
        except iostream.StreamClosedError:
            self.gone = True
            raise httputil.HTTPInputError("the browser closed the connection") from None

    @property
    def streaming(self) -> bool:
        """Data has gone to the browser."""
        return getattr(self, "_headers_sent", False)


# A comment (to its end, or the page's if unclosed), skipped, or the first
# script or end of the head outside one.
SCRIPT_OR_HEAD_END = re.compile(
    rb"<!--.*?(?:-->|\Z)|(<script\b|</head>)", re.IGNORECASE | re.DOTALL
)


def with_script(page: bytes, tag: bytes) -> bytes:
    """`page` with `tag` before its first script or the end of its head,
    whichever comes first outside comments, so it runs before any of the
    page's own scripts."""
    for match in SCRIPT_OR_HEAD_END.finditer(page):
        if match.group(1):
            at = match.start()
            return page[:at] + tag + page[at:]
    return page


def _forward_headers(
    request: httputil.HTTPServerRequest, token: str, plain: bool = False, host: str = ""
):
    headers = httputil.HTTPHeaders()
    for name, value in request.headers.get_all():
        lower = name.lower()
        # No cookies either way: the only cookies on this host are the
        # router's own (nothing upstream may set one, see flush_headers), and
        # the request is authenticated with the user's Hub token.
        if lower in HOP_BY_HOP or lower in ("host", "authorization", "content-length", "cookie"):
            continue
        # A page the router adds to (`inject`) must come uncompressed.
        if plain and lower == "accept-encoding":
            continue
        if lower in CONDITIONAL_HEADERS:
            continue
        # A range asked for only if the copy is unchanged (If-Range, dropped
        # above) would otherwise be sent from a newer one: the whole reply instead.
        if lower == "range" and "If-Range" in request.headers:
            continue
        if lower == "referer":
            value = without_token_url(value)
        headers.add(name, value)
    headers["Authorization"] = f"token {token}"
    headers["X-Forwarded-For"] = request.remote_ip
    headers["X-Forwarded-Proto"] = request.protocol
    headers["X-Forwarded-Host"] = request.host
    # The Hub proxy routes by this name when the Hub gives each user a host
    # name of their own (HubClient.server_host); the connection, and the name
    # TLS checks, stay the proxy's.
    if host:
        headers["Host"] = host
    return headers


def abort(handler: web.RequestHandler) -> None:
    """The reply is cut short (the backend failed after the status line went
    out): the connection is closed, not finished, so the browser sees a reply
    that is incomplete and does not keep it."""
    handler.request.connection.close()


async def proxy_http(
    handler: web.RequestHandler,
    url: str,
    token: str,
    *,
    body: bytes | None = None,
    validate_cert: bool = True,
    timeout: float = 24 * 3600,
    cache: bool = False,
    inject: bytes | None = None,
    host: str = "",
):
    """`inject`: added to an HTML page (200, uncompressed, up to INJECT_MAX)
    before its first script; any other reply is relayed unchanged."""
    request = handler.request
    if body is None:
        body = request.body
    if not body:
        body = b"" if request.method in ("POST", "PUT", "PATCH") else None
    stream = _Stream(handler, cache, inject)
    client = SimpleAsyncHTTPClient(force_instance=True, max_body_size=MAX_BODY)
    headers = _forward_headers(request, token, plain=inject is not None, host=host)
    req = httpclient.HTTPRequest(
        url,
        method=request.method,
        headers=headers,
        body=body,
        allow_nonstandard_methods=True,
        follow_redirects=False,
        decompress_response=False,
        validate_cert=validate_cert,
        connect_timeout=30,
        request_timeout=timeout,
        header_callback=stream.header_cb,
        streaming_callback=stream.body_cb,
    )
    try:
        await client.fetch(req, raise_error=False)
    except httpclient.HTTPClientError as e:
        if stream.gone:
            # The browser left and the request to the backend was ended on purpose.
            return
        if stream.streaming:
            return abort(handler)
        # 599: connection problems; a backend error status is not raised
        # (raise_error=False) and has already been relayed.
        if e.code == 599:
            raise web.HTTPError(502, f"upstream unreachable: {e}") from None
        raise
    except (OSError, httpclient.HTTPError) as e:
        if stream.streaming:
            return abort(handler)
        raise web.HTTPError(502, f"upstream unreachable: {e}") from None
    finally:
        client.close()
    if not getattr(stream, "_headers_sent", False):
        # Empty body, or a page held for `inject`: headers were never flushed
        # by body_cb.
        stream.flush_headers()
    if stream.held is not None:
        page = with_script(b"".join(stream.held), stream.inject)
        stream.held = None
        handler.set_header("Content-Length", len(page))
        handler.write(page)
        # Finished (and the request's slot freed) only once the browser has
        # the page, as for a streamed reply.
        try:
            await stream._flushed(handler.flush())
        except httputil.HTTPInputError:
            return
    handler.finish()


class WebSocketRelay:
    """Relays one browser WebSocket to one backend WebSocket."""

    def __init__(self, handler: websocket.WebSocketHandler):
        self.handler = handler
        self.backend: websocket.WebSocketClientConnection | None = None
        # Bytes handed to each side and not yet written to its socket.
        self.pending = {"browser": 0, "backend": 0}

    def _forward(self, side: str, conn, message) -> None:
        """Write `message` to `conn`, closing both ends when that side has more
        than PENDING_MAX bytes unsent: a peer that stops reading would
        otherwise make the router buffer without limit."""
        # Every frame costs the router a future and a callback too, so an empty
        # message counts as well.
        # Bytes as queued: a text message is sent as UTF-8.
        payload = message.encode() if isinstance(message, str) else message
        size = len(payload) + FRAME_COST
        if self.pending[side] and self.pending[side] + size > PENDING_MAX:
            self.handler.close(code=1009, reason="peer is not reading")
            self.close()
            return
        user = getattr(self.handler, "user_name", "")
        if not take(user, size):
            self.handler.close(code=1013, reason="router busy")
            self.close()
            return
        self.pending[side] += size

        def done():
            self.pending[side] -= size
            give(user, size)

        def sent(fut):
            done()
            if not fut.cancelled():
                fut.exception()  # a closed connection is handled by on_close

        try:
            conn.write_message(message, binary=isinstance(message, bytes)).add_done_callback(sent)
        except websocket.WebSocketClosedError:
            done()

    async def connect(
        self,
        url: str,
        token: str,
        subprotocols,
        validate_cert: bool = True,
        host: str = "",
    ):
        headers = _forward_headers(self.handler.request, token, host=host)
        req = httpclient.HTTPRequest(url, headers=headers, validate_cert=validate_cert)

        def on_message(message):
            if message is None:
                self.handler.close()
            else:
                self._forward("browser", self.handler, message)

        self.backend = await websocket.websocket_connect(
            req,
            on_message_callback=on_message,
            subprotocols=subprotocols,
            ping_interval=30,
            # Tornado holds a whole message in memory before passing it on.
            max_message_size=PENDING_MAX,
        )

    def send(self, message):
        if self.backend is not None:
            self._forward("backend", self.backend, message)

    def close(self):
        if self.backend is not None:
            self.backend.close()
            self.backend = None
