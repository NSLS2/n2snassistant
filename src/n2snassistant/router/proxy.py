"""Forwarding HTTP (buffered or streamed, so server-sent events work) and
WebSockets to the user's server through the Hub proxy, with the user's token.

Modelled on jupyter-server-proxy's ProxyHandler, reduced to what the router
needs: the target is always `{proxy_url}/user/<name>/<server>/opencode<path>`.
"""

from __future__ import annotations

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

# The most of an HTML page held back to add the home link to; a larger page is
# sent as it is, without the link, so one user's page cannot fill the router's memory.
HOLD_MAX = 8 << 20
# The same for all pages held at once, by every user: past it, a page goes out
# as it is.
HOLD_TOTAL_MAX = 128 << 20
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
# Bytes held or unsent now, over all requests and relays of the router, and by
# user: one user may use twice the per-request limit, so no single user can
# take the router-wide budget from the others.
totals = {"held": 0, "pending": 0}
by_user: dict[str, dict[str, int]] = {"held": {}, "pending": {}}


def take(kind: str, user: str, size: int) -> bool:
    """Count `size` bytes of `kind` for `user`, if both budgets allow it."""
    if kind == "held":
        total_max, user_max = HOLD_TOTAL_MAX, 2 * HOLD_MAX
    else:
        total_max, user_max = PENDING_TOTAL_MAX, 2 * PENDING_MAX
    mine = by_user[kind].get(user, 0)
    if totals[kind] + size > total_max or mine + size > user_max:
        return False
    totals[kind] += size
    by_user[kind][user] = mine + size
    return True


def give(kind: str, user: str, size: int) -> None:
    totals[kind] -= size
    left = by_user[kind].get(user, 0) - size
    if left > 0:
        by_user[kind][user] = left
    else:
        by_user[kind].pop(user, None)


def add_before_body_end(page: bytes, html: bytes) -> bytes:
    """`html` inserted before the last </body>, or appended when there is none."""
    at = page.lower().rfind(b"</body>")
    return page + html if at < 0 else page[:at] + html + page[at:]


class _Stream:
    """Collects the backend's status line and headers, relays the body. With
    `add_html`, an uncompressed HTML reply is held back (up to HOLD_MAX) and sent
    whole with `add_html` added before </body>; anything else streams as usual."""

    def __init__(self, handler: web.RequestHandler, add_html: bytes = b"", cache: bool = False):
        self.handler = handler
        self.add_html = add_html
        self.cache = cache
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
        if not getattr(self, "_headers_sent", False):
            html = self.headers.get("Content-Type", "").lower().startswith("text/html")
            plain = self.headers.get("Content-Encoding", "identity").lower() == "identity"
            if self.add_html and html and plain:
                self.held = []
            self.flush_headers()
            self._headers_sent = True
        if self.held is not None:
            if self.held_size + len(chunk) <= HOLD_MAX and take("held", self.user, len(chunk)):
                self.held_size += len(chunk)
                self.held.append(chunk)
                return None
            # Too big to hold: what was held goes out as it is, then the rest streams.
            chunk = b"".join(self.held) + chunk
            self.release_held()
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
        """Data has gone to the browser: a page still held has not."""
        return getattr(self, "_headers_sent", False) and self.held is None

    @property
    def user(self) -> str:
        return getattr(self.handler, "user_name", "")

    def release_held(self):
        give("held", self.user, self.held_size)
        self.held_size = 0
        self.held = None

    def finish_held(self):
        if self.held is not None:
            self.handler.write(add_before_body_end(b"".join(self.held), self.add_html))
            self.release_held()


def _forward_headers(request: httputil.HTTPServerRequest, token: str):
    headers = httputil.HTTPHeaders()
    for name, value in request.headers.get_all():
        lower = name.lower()
        # No cookies either way: the only cookies on this host are the
        # router's own (nothing upstream may set one, see flush_headers), and
        # the request is authenticated with the user's Hub token.
        if lower in HOP_BY_HOP or lower in ("host", "authorization", "content-length", "cookie"):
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
    validate_cert: bool = True,
    timeout: float = 24 * 3600,
    add_html: bytes = b"",
    cache: bool = False,
):
    request = handler.request
    body = request.body
    if not body:
        body = b"" if request.method in ("POST", "PUT", "PATCH") else None
    stream = _Stream(handler, add_html, cache)
    client = SimpleAsyncHTTPClient(force_instance=True, max_body_size=MAX_BODY)
    headers = _forward_headers(request, token)
    if add_html:
        # Uncompressed, so the HTML can be changed.
        headers["Accept-Encoding"] = "identity"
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
    fetched = False
    try:
        await client.fetch(req, raise_error=False)
        fetched = True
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
        if not fetched and stream.held is not None:
            stream.release_held()
    if not getattr(stream, "_headers_sent", False):
        # Empty body: headers were never flushed by body_cb.
        stream.flush_headers()
    stream.finish_held()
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
        if not take("pending", user, size):
            self.handler.close(code=1013, reason="router busy")
            self.close()
            return
        self.pending[side] += size

        def done():
            self.pending[side] -= size
            give("pending", user, size)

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
    ):
        headers = _forward_headers(self.handler.request, token)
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
