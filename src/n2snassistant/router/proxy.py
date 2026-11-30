"""Forwarding HTTP (buffered or streamed, so server-sent events work) and
WebSockets to the user's server through the Hub proxy, with the user's token.

Modelled on jupyter-server-proxy's ProxyHandler, reduced to what the router
needs: the target is always `{proxy_url}/user/<name>/<server>/opencode<path>`.
"""

from __future__ import annotations

from tornado import httpclient, httputil, web, websocket
from tornado.simple_httpclient import SimpleAsyncHTTPClient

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


class _Stream:
    """Collects the backend's status line and headers, relays the body."""

    def __init__(self, handler: web.RequestHandler):
        self.handler = handler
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
        h.set_status(self.status, self.reason or None)
        h.clear_header("Content-Type")
        h.clear_header("Server")
        for name, value in self.headers.get_all():
            if name.lower() in HOP_BY_HOP or name.lower() == "content-length":
                continue
            if name.lower() == "set-cookie":
                h.add_header(name, value)
            else:
                h.set_header(name, value)

    def body_cb(self, chunk: bytes):
        if not getattr(self, "_headers_sent", False):
            self.flush_headers()
            self._headers_sent = True
        self.handler.write(chunk)
        self.handler.flush()


def _forward_headers(request: httputil.HTTPServerRequest, token: str, drop_cookies: set[str]):
    headers = httputil.HTTPHeaders()
    for name, value in request.headers.get_all():
        lower = name.lower()
        if lower in HOP_BY_HOP or lower in ("host", "authorization", "content-length"):
            continue
        if lower == "cookie":
            kept = [
                c.strip()
                for c in value.split(";")
                if c.strip() and c.strip().split("=", 1)[0] not in drop_cookies
            ]
            if kept:
                headers.add("Cookie", "; ".join(kept))
            continue
        headers.add(name, value)
    headers["Authorization"] = f"token {token}"
    headers["X-Forwarded-For"] = request.remote_ip
    headers["X-Forwarded-Proto"] = request.protocol
    headers["X-Forwarded-Host"] = request.host
    return headers


async def proxy_http(
    handler: web.RequestHandler,
    url: str,
    token: str,
    *,
    validate_cert: bool = True,
    drop_cookies: set[str] = frozenset(),
    timeout: float = 24 * 3600,
):
    request = handler.request
    body = request.body
    if not body:
        body = b"" if request.method in ("POST", "PUT", "PATCH") else None
    stream = _Stream(handler)
    client = SimpleAsyncHTTPClient(force_instance=True, max_body_size=MAX_BODY)
    req = httpclient.HTTPRequest(
        url,
        method=request.method,
        headers=_forward_headers(request, token, drop_cookies),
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
        # 599: connection problems; a backend error status is not raised
        # (raise_error=False) and has already been relayed.
        if e.code == 599:
            raise web.HTTPError(502, f"upstream unreachable: {e}") from None
        raise
    except (OSError, httpclient.HTTPError) as e:
        raise web.HTTPError(502, f"upstream unreachable: {e}") from None
    finally:
        client.close()
    if not getattr(stream, "_headers_sent", False):
        # Empty body: headers were never flushed by body_cb.
        stream.flush_headers()
    handler.finish()


class WebSocketRelay:
    """Relays one browser WebSocket to one backend WebSocket."""

    def __init__(self, handler: websocket.WebSocketHandler):
        self.handler = handler
        self.backend: websocket.WebSocketClientConnection | None = None

    async def connect(
        self,
        url: str,
        token: str,
        subprotocols,
        validate_cert: bool = True,
        drop_cookies: set[str] = frozenset(),
    ):
        headers = _forward_headers(self.handler.request, token, drop_cookies)
        req = httpclient.HTTPRequest(url, headers=headers, validate_cert=validate_cert)

        def on_message(message):
            if message is None:
                self.handler.close()
            else:
                self.handler.write_message(message, binary=isinstance(message, bytes))

        self.backend = await websocket.websocket_connect(
            req,
            on_message_callback=on_message,
            subprotocols=subprotocols,
            ping_interval=30,
            max_message_size=MAX_BODY,
        )

    def send(self, message):
        if self.backend is not None:
            self.backend.write_message(message, binary=isinstance(message, bytes))

    def close(self):
        if self.backend is not None:
            self.backend.close()
            self.backend = None
