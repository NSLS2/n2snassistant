import asyncio
import hashlib
import json
import re
import time
import urllib.parse
from types import SimpleNamespace
from unittest import mock

import pytest
from jupyterhub.services.auth import HubOAuthCallbackHandler
from tornado import httpclient, httputil, iostream, web
from tornado.httpserver import HTTPServer
from tornado.simple_httpclient import SimpleAsyncHTTPClient
from tornado.testing import bind_unused_port

from n2snassistant.router import proxy
from n2snassistant.router.app import log_request
from n2snassistant.router.connection_handlers import Callback
from n2snassistant.router.handlers import (
    TOUCH_FIX,
    TOUCH_FIX_TAG,
    TOUCH_QUERIES,
    Base,
    Enter,
    EntraCallback,
    Landing,
    OAuthCallback,
    Open,
    OpenCode,
    Reserved,
    ServerPage,
    SignIn,
    local_path,
    ui_label,
)
from n2snassistant.router.logs import PathOnlyLogs
from n2snassistant.router.pages import DEFAULT_TEMPLATE
from n2snassistant.router.proxy import (
    FRAME_COST,
    PENDING_MAX,
    WebSocketRelay,
    _Stream,
)
from n2snassistant.urls import response_header, without_token


@pytest.fixture(autouse=True)
def fresh_totals():
    """Each test starts with nothing unsent router-wide."""
    proxy.totals.update(pending=0)
    proxy.by_user.clear()


class FakeHandler:
    """Takes the data at once; `delivered` makes the browser slow or gone."""

    def __init__(self, delivered=None):
        self.out = b""
        self.writes = []
        self.headers = {}
        self.delivered = delivered
        self.finished = False
        self.closed = False
        self.status = None
        self.request = SimpleNamespace(
            connection=SimpleNamespace(close=lambda: setattr(self, "closed", True)),
            method="GET",
            body=b"",
            headers=httputil.HTTPHeaders(),
            remote_ip="192.0.2.1",
            protocol="https",
            host="assistant.example",
        )

    def finish(self):
        self.finished = True

    def set_status(self, status, reason=None):
        self.status = status

    def clear_header(self, _):
        pass

    def set_header(self, name, value):
        self.headers[name] = value

    add_header = set_header

    def write(self, chunk):
        self.out += chunk
        self.writes.append(chunk)

    def flush(self):
        if self.delivered is not None:
            return self.delivered
        done = asyncio.get_running_loop().create_future()
        done.set_result(None)
        return done


async def relay(headers, chunks, handler=None):
    handler = handler or FakeHandler()
    stream = _Stream(handler)
    stream.header_cb("HTTP/1.1 200 OK\r\n")
    for line in headers:
        stream.header_cb(line + "\r\n")
    for chunk in chunks:
        waiting = stream.body_cb(chunk)
        if waiting is not None:
            await waiting
    return handler.out


async def test_an_html_page_in_pieces_is_relayed_unchanged():
    out = await relay(["Content-Type: text/html"], [b"<body><p>", b"x</p></bo", b"dy>"])
    assert out == b"<body><p>x</p></body>"


async def test_a_page_cannot_be_reused_from_the_browser_cache():
    handler = FakeHandler()
    stream = _Stream(handler)
    stream.header_cb("HTTP/1.1 200 OK\r\n")
    for line in (
        "Content-Type: text/html",
        'ETag: "abc"',
        "Last-Modified: x",
        "Cache-Control: max-age=60",
    ):
        stream.header_cb(line + "\r\n")
    await stream.body_cb(b"<body></body>")
    assert "ETag" not in handler.headers and "Last-Modified" not in handler.headers
    assert handler.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "headers",
    [
        ["Content-Type: text/html", "Content-Encoding: gzip"],
        ["Content-Type: text/javascript"],
        ["Content-Type: application/json"],
    ],
)
async def test_no_reply_can_be_kept_by_the_browser(headers):
    handler = FakeHandler()
    caching = [
        "Cache-Control: public, max-age=31536000, immutable",
        "Expires: Thu, 01 Jan 2099 00:00:00 GMT",
        "Age: 5",
        'ETag: "abc"',
        "Last-Modified: Thu, 01 Jan 2026 00:00:00 GMT",
    ]
    await relay(headers + caching, [b"x"], handler=handler)
    assert handler.headers["Cache-Control"] == "no-store"
    for name in ("Expires", "Age", "ETag", "Last-Modified"):
        assert name not in handler.headers


async def asset_reply(status, cache, headers=()):
    handler = FakeHandler()
    stream = _Stream(handler, cache=cache)
    stream.header_cb(f"HTTP/1.1 {status} X\r\n")
    for line in ("Content-Type: text/css", "Expires: Thu, 01 Jan 2099 00:00:00 GMT", *headers):
        stream.header_cb(line + "\r\n")
    stream.flush_headers()
    return handler


async def test_an_asset_is_kept_by_the_browser_with_the_routers_own_header():
    handler = await asset_reply(200, True, ["Cache-Control: no-store", 'ETag: "abc"'])
    assert handler.headers["Cache-Control"] == proxy.ASSET_CACHE
    assert "private" in proxy.ASSET_CACHE and "immutable" in proxy.ASSET_CACHE
    for name in ("Expires", "ETag"):
        assert name not in handler.headers


@pytest.mark.parametrize(
    ("upstream", "sent"),
    [
        ([], "Cookie, Service-Worker"),
        (["Vary: Accept-Encoding"], "Accept-Encoding, Cookie, Service-Worker"),
        (
            ["Vary: Accept-Encoding", "Vary: Origin, cookie"],
            "Accept-Encoding, Origin, cookie, Service-Worker",
        ),
        (["Vary: service-worker"], "service-worker, Cookie"),
        (["Vary: *"], "*"),
    ],
)
async def test_an_asset_is_reused_only_with_its_cookie_and_never_as_a_worker_script(upstream, sent):
    handler = await asset_reply(200, True, upstream)
    assert handler.headers["Vary"] == sent


@pytest.mark.parametrize(
    ("status", "cache"),
    [(200, False), (206, True), (301, True), (304, True), (404, True), (500, True)],
)
async def test_nothing_but_a_whole_asset_is_kept(status, cache):
    handler = await asset_reply(status, cache, ["Cache-Control: max-age=31536000"])
    assert handler.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(("upstream", "sent"), [(301, 302), (308, 307), (302, 302), (200, 200)])
def test_a_redirect_without_a_body_is_not_kept_either(upstream, sent):
    handler = FakeHandler()
    stream = _Stream(handler)
    stream.header_cb(f"HTTP/1.1 {upstream} X\r\n")
    stream.header_cb("Location: /elsewhere\r\n")
    stream.header_cb("Cache-Control: max-age=31536000\r\n")
    stream.flush_headers()
    assert handler.status == sent
    assert handler.headers["Cache-Control"] == "no-store"


def test_conditional_requests_are_not_passed_on():
    request = SimpleNamespace(
        headers=httputil.HTTPHeaders(
            {
                "If-None-Match": '"abc"',
                "If-Modified-Since": "x",
                "If-Range": '"abc"',
                "Accept": "*/*",
            }
        ),
        remote_ip="192.0.2.1",
        protocol="https",
        host="assistant.example",
    )
    headers = proxy._forward_headers(request, "user-token")
    assert "Accept" in headers
    for name in ("If-None-Match", "If-Modified-Since", "If-Range"):
        assert name not in headers


@pytest.mark.parametrize(("if_range", "kept"), [(True, False), (False, True)])
def test_a_range_on_condition_becomes_the_whole_reply(if_range, kept):
    sent = {"Range": "bytes=100-"}
    if if_range:
        sent["If-Range"] = '"abc"'
    request = SimpleNamespace(
        headers=httputil.HTTPHeaders(sent),
        remote_ip="192.0.2.1",
        protocol="https",
        host="assistant.example",
    )
    assert ("Range" in proxy._forward_headers(request, "user-token")) is kept


async def test_other_replies_stream_unchanged():
    assert await relay(["Content-Type: application/json"], [b"{}"]) == b"{}"
    gz = await relay(["Content-Type: text/html", "Content-Encoding: gzip"], [b"\x1f\x8b"])
    assert gz == b"\x1f\x8b"


async def test_the_backend_is_read_no_faster_than_the_browser_takes_the_data():
    delivered = asyncio.get_running_loop().create_future()
    handler = FakeHandler(delivered)
    stream = _Stream(handler)
    stream.header_cb("HTTP/1.1 200 OK\r\n")
    waiting = asyncio.ensure_future(stream.body_cb(b"x" * 100))
    await asyncio.sleep(0.01)
    assert not waiting.done()
    delivered.set_result(None)
    await waiting


async def test_a_browser_that_has_gone_ends_the_request_to_the_backend():
    delivered = asyncio.get_running_loop().create_future()
    delivered.set_exception(iostream.StreamClosedError())
    stream = _Stream(FakeHandler(delivered))
    stream.header_cb("HTTP/1.1 200 OK\r\n")
    with pytest.raises(httputil.HTTPInputError):
        await stream.body_cb(b"x")


@pytest.fixture
async def streaming_backend():
    """A server that sends eight chunks of 70 kB, each flushed at once."""

    class Chunks(web.RequestHandler):
        async def get(self):
            for _ in range(8):
                self.write(b"x" * 70000)
                await self.flush()

    sock, port = bind_unused_port()
    server = HTTPServer(web.Application([("/", Chunks)]))
    server.add_sockets([sock])
    yield f"http://127.0.0.1:{port}/"
    server.stop()


@pytest.mark.parametrize("cls", [OpenCode, web.RequestHandler])
async def test_a_web_ui_page_is_never_answered_304_by_the_router(cls):
    class Page(cls):
        async def prepare(self):
            pass

        async def get(self):
            self.write(b"<body>x</body>")

    sock, port = bind_unused_port()
    server = HTTPServer(web.Application([("/", Page)]))
    server.add_sockets([sock])
    client = SimpleAsyncHTTPClient(force_instance=True)
    try:
        r = await client.fetch(
            f"http://127.0.0.1:{port}/", headers={"If-None-Match": "*"}, raise_error=False
        )
    finally:
        client.close()
        server.stop()
    # Tornado's own default answers 304; the web UI handler does not.
    assert r.code == (200 if cls is OpenCode else 304)


async def test_text_websocket_messages_count_their_utf8_bytes():
    peer = StalledPeer()
    WebSocketRelay(peer)._forward("browser", peer, "\U0001f600" * 10)
    assert proxy.totals["pending"] == 40 + FRAME_COST


def stream_through(url, handler):
    stream = _Stream(handler)
    client = SimpleAsyncHTTPClient(force_instance=True)
    request = httpclient.HTTPRequest(
        url,
        header_callback=stream.header_cb,
        streaming_callback=stream.body_cb,
        request_timeout=10,
    )
    return client, asyncio.ensure_future(client.fetch(request, raise_error=False))


async def test_the_real_client_waits_for_the_browser_before_it_reads_more(streaming_backend):
    gate = asyncio.get_running_loop().create_future()
    handler = FakeHandler(gate)
    client, fetch = stream_through(streaming_backend, handler)
    try:
        await asyncio.sleep(0.3)
        assert len(handler.writes) == 1 and not fetch.done()
        gate.set_result(None)
        await fetch
        assert len(handler.out) == 8 * 70000
    finally:
        client.close()


async def test_a_browser_that_has_gone_ends_the_proxied_request_quietly(streaming_backend):
    gone = asyncio.get_running_loop().create_future()
    gone.set_exception(iostream.StreamClosedError())
    handler = FakeHandler(gone)
    await asyncio.wait_for(proxy.proxy_http(handler, streaming_backend, "tok"), 10)
    assert len(handler.writes) == 1


@pytest.mark.parametrize(
    ("url", "kept"),
    [
        ("/", True),
        ("/?assistant=open", True),
        ("/_assistant/connections", True),
        ("//attacker.example/", False),
        ("/\\attacker.example/", False),
        ("https://attacker.example/", False),
        ("/a\r\nSet-Cookie: x=1", False),
    ],
)
def test_the_hub_sign_in_returns_only_to_a_local_path(url, kept):
    assert local_path(url) == (url if kept else "/")


def test_the_oauth_callback_never_redirects_off_the_host():
    sent = []
    handler = object.__new__(OAuthCallback)
    with mock.patch.object(
        HubOAuthCallbackHandler, "redirect", lambda self, url, *a, **k: sent.append(url)
    ):
        OAuthCallback.redirect(handler, "//attacker.example/")
    assert sent == ["/"]


def test_the_access_log_leaves_out_the_query(caplog):
    # What Tornado's default access log would print: the URI with its query.
    uri = "/_assistant/slack/callback?code=SECRETCODE&state=SECRETSTATE"
    request = SimpleNamespace(
        method="GET",
        uri=uri,
        path=uri.split("?")[0],
        remote_ip="192.0.2.1",
        request_time=lambda: 0.01,
    )
    handler = SimpleNamespace(get_status=lambda: 302, request=request)
    with caplog.at_level("INFO", logger="tornado.access"):
        log_request(handler)
    assert "/_assistant/slack/callback" in caplog.text
    assert "SECRET" not in caplog.text


def access_request(path, ip="192.0.2.1"):
    return SimpleNamespace(
        method="GET", uri=path, path=path, remote_ip=ip, request_time=lambda: 0.01
    )


def access_lines(caplog, path, status, ip="192.0.2.1"):
    caplog.clear()
    handler = SimpleNamespace(get_status=lambda: status, request=access_request(path, ip))
    with caplog.at_level("INFO", logger="tornado.access"):
        log_request(handler)
    return [r for r in caplog.records if r.name == "tornado.access"]


@pytest.fixture
def clock(monkeypatch):
    """A clock for the refusal log; the table of recent refusals starts empty."""
    now = [1000.0]
    monkeypatch.setattr("n2snassistant.router.logs.time.monotonic", lambda: now[0])
    monkeypatch.setattr("n2snassistant.router.logs._denied", {})
    return now


def test_the_balancers_health_check_is_not_logged_unless_it_fails(caplog, clock):
    assert access_lines(caplog, "/_assistant/health", 200) == []
    assert len(access_lines(caplog, "/_assistant/health", 500)) == 1
    assert len(access_lines(caplog, "/_assistant/status", 200)) == 1


def test_a_refusal_repeated_within_a_minute_is_logged_once(caplog, clock):
    assert len(access_lines(caplog, "/api/event", 403)) == 1
    assert access_lines(caplog, "/api/event", 403) == []
    clock[0] += 61
    assert len(access_lines(caplog, "/api/event", 403)) == 1


def test_a_refusal_for_another_client_or_path_is_still_logged(caplog, clock):
    assert len(access_lines(caplog, "/api/event", 403)) == 1
    assert len(access_lines(caplog, "/api/event", 403, ip="192.0.2.2")) == 1
    assert len(access_lines(caplog, "/api/other", 403)) == 1
    assert len(access_lines(caplog, "/api/event", 401, ip="192.0.2.3")) == 1


def test_only_refusals_are_held_back(caplog, clock):
    assert len(access_lines(caplog, "/api/event", 403)) == 1
    assert len(access_lines(caplog, "/api/event", 200)) == 1
    assert len(access_lines(caplog, "/api/event", 500)) == 1


def test_the_refusal_table_stays_within_its_limit(caplog, clock):
    from n2snassistant.router import logs

    for i in range(logs.MAX_DENIED + 500):
        assert len(access_lines(caplog, f"/p{i}", 403)) == 1
    assert len(logs._denied) == logs.MAX_DENIED
    # The newest refusal is still remembered, the oldest was forgotten.
    assert access_lines(caplog, f"/p{logs.MAX_DENIED + 499}", 403) == []
    assert len(access_lines(caplog, "/p0", 403)) == 1
    assert len(logs._denied) == logs.MAX_DENIED


def test_expired_refusals_are_dropped_from_the_table(caplog, clock):
    from n2snassistant.router import logs

    for i in range(10):
        access_lines(caplog, f"/p{i}", 403)
    clock[0] += 61
    access_lines(caplog, "/new", 403)
    assert list(logs._denied) == [("192.0.2.1", "/new")]


def test_the_exception_log_and_the_access_log_agree_on_a_refusal(caplog, clock):
    def one_refused_request():
        request = access_request("/api/event")
        handler = SimpleNamespace(
            request=request, get_status=lambda: 403, _request_summary=lambda: "GET /api/event"
        )
        caplog.clear()
        with caplog.at_level("INFO"):
            PathOnlyLogs.log_exception(
                handler, web.HTTPError, web.HTTPError(403, "no session"), None
            )
            log_request(handler)
        return sorted(r.name for r in caplog.records if r.name.startswith("tornado."))

    assert one_refused_request() == ["tornado.access", "tornado.general"]  # the first of them
    assert one_refused_request() == []  # its repeat: both lines held back


class StalledPeer:
    """A WebSocket whose writes are never sent on (a reader that stopped reading)."""

    def __init__(self):
        self.closed = None

    def write_message(self, message, binary=False):
        return asyncio.get_running_loop().create_future()

    def close(self, code=None, reason=None):
        self.closed = code


async def test_a_websocket_peer_that_stops_reading_is_closed():
    browser = StalledPeer()
    relay = WebSocketRelay(browser)
    chunk = b"x" * (1 << 20)
    for _ in range(PENDING_MAX // (len(chunk) + FRAME_COST)):
        relay._forward("browser", browser, chunk)
    assert browser.closed is None
    relay._forward("browser", browser, chunk)
    assert browser.closed == 1009


async def test_all_websockets_together_have_a_budget(monkeypatch):
    monkeypatch.setattr(proxy, "PENDING_TOTAL_MAX", 3 * FRAME_COST)
    peers = [StalledPeer() for _ in range(3)]
    for peer in peers:
        WebSocketRelay(peer)._forward("browser", peer, b"")
    assert [p.closed for p in peers] == [None, None, None]
    late = StalledPeer()
    WebSocketRelay(late)._forward("browser", late, b"")
    assert late.closed == 1013


async def test_sent_websocket_bytes_leave_the_budget():
    class Peer(StalledPeer):
        def write_message(self, message, binary=False):
            done = asyncio.get_running_loop().create_future()
            done.set_result(None)
            return done

    peer = Peer()
    WebSocketRelay(peer)._forward("browser", peer, b"x" * 100)
    await asyncio.sleep(0)
    assert proxy.totals["pending"] == 0


async def test_one_user_has_only_a_share_of_the_websocket_budget():
    def relay_of(user):
        peer = StalledPeer()
        peer.user_name = user
        return peer, WebSocketRelay(peer)

    peers = []
    for _ in range(3):
        peer, relay = relay_of("jdoe")
        relay._forward("browser", peer, b"x" * (PENDING_MAX - FRAME_COST))
        peers.append(peer)
    assert [p.closed for p in peers] == [None, None, 1013]
    other, relay = relay_of("jroe")
    relay._forward("browser", other, b"x")
    assert other.closed is None


def test_a_304_from_upstream_is_not_passed_on():
    handler = FakeHandler()
    stream = _Stream(handler)
    stream.header_cb("HTTP/1.1 304 Not Modified\r\n")
    stream.flush_headers()
    assert handler.status == 502


async def test_a_large_single_websocket_message_still_passes():
    browser = StalledPeer()
    relay = WebSocketRelay(browser)
    relay._forward("browser", browser, b"x" * (PENDING_MAX + 1))
    assert browser.closed is None


async def test_empty_websocket_messages_count_towards_the_limit():
    browser = StalledPeer()
    relay = WebSocketRelay(browser)
    for _ in range(PENDING_MAX // FRAME_COST + 1):
        relay._forward("browser", browser, b"")
        if browser.closed:
            break
    assert browser.closed == 1009


@pytest.mark.parametrize(
    ("query", "kept"),
    [
        ("", ""),
        ("token=abc", ""),
        ("a=1&token=abc&b=2", "a=1&b=2"),
        ("TOKEN=abc&%74oken=def&token&a=1", "a=1"),
        ("tokens=1&x_token=2", "tokens=1&x_token=2"),
    ],
)
def test_a_token_in_the_url_is_not_passed_on(query, kept):
    assert without_token(query) == kept


def test_error_logs_name_the_path_only(caplog):
    handler = object.__new__(OAuthCallback)
    handler.request = SimpleNamespace(
        method="GET",
        path="/_assistant/oauth_callback",
        uri="/_assistant/oauth_callback?code=SECRETCODE&state=SECRETSTATE",
        remote_ip="192.0.2.1",
    )
    with caplog.at_level("WARNING"):
        handler.log_exception(web.HTTPError, web.HTTPError(403, "state does not match"), None)
        try:
            raise ValueError("boom")
        except ValueError as e:
            handler.log_exception(ValueError, e, e.__traceback__)
    assert "/_assistant/oauth_callback" in caplog.text and "SECRET" not in caplog.text


def test_a_token_in_the_referer_is_not_passed_on():
    request = SimpleNamespace(
        headers=httputil.HTTPHeaders(
            {"Referer": "https://assistant.example/?token=hubtoken&x=1#top"}
        ),
        remote_ip="192.0.2.1",
        protocol="https",
        host="assistant.example",
    )
    headers = proxy._forward_headers(request, "user-token")
    assert headers["Referer"] == "https://assistant.example/?x=1#top"


def test_router_pages_cannot_be_framed():
    shown = {}
    handler = SimpleNamespace(
        callback_page=False,
        app_mode=False,
        scheme="",
        request=SimpleNamespace(path="/x", method="GET"),
        conf=SimpleNamespace(page_template=DEFAULT_TEMPLATE),
        set_status=lambda s: None,
        set_header=lambda k, v: shown.__setitem__(k, v),
        finish=lambda body: None,
    )
    Base.page(handler, "t", "<p>x</p>")
    assert shown["Content-Security-Policy"] == "frame-ancestors 'none'"
    assert shown["X-Frame-Options"] == "DENY"
    assert shown["Referrer-Policy"] == "same-origin"


@pytest.mark.parametrize("cls", [Landing, OpenCode])
async def test_only_sw_js_may_become_a_service_worker(cls):
    handler = object.__new__(cls)
    handler.request = SimpleNamespace(
        method="GET", path="/", uri="/", headers={"Service-Worker": "script"}
    )
    handler.hub_auth = SimpleNamespace(get_user=lambda h, sync=True: asyncio.sleep(0))
    with pytest.raises(web.HTTPError) as e:
        await cls.prepare(handler)
    assert e.value.status_code == 403


def test_no_cookies_go_upstream():
    request = SimpleNamespace(
        headers=httputil.HTTPHeaders({"Cookie": "__Host-assistant-signin=x; other=y"}),
        remote_ip="192.0.2.1",
        protocol="https",
        host="assistant.example",
    )
    assert "Cookie" not in proxy._forward_headers(request, "user-token")


def test_upstream_cannot_set_a_cookie():
    set_headers = []
    handler = SimpleNamespace(
        set_status=lambda *a: None,
        clear_header=lambda name: None,
        set_header=lambda k, v: set_headers.append(k),
        add_header=lambda k, v: set_headers.append(k),
    )
    stream = SimpleNamespace(
        handler=handler,
        status=200,
        reason="OK",
        cache=False,
        headers=httputil.HTTPHeaders(
            {"Content-Type": "text/plain", "Set-Cookie": "__Host-assistant-signin=evil; Path=/"}
        ),
    )
    _Stream.flush_headers(stream)
    assert set_headers == ["Content-Type", "Cache-Control"]


@pytest.mark.parametrize(
    ("protocol", "name"), [("https", "__Host-assistant-slack"), ("http", "assistant-slack")]
)
def test_state_cookies_are_host_cookies_on_https(protocol, name):
    sent = {}
    handler = object.__new__(Base)
    handler.request = SimpleNamespace(protocol=protocol)
    handler.set_secure_cookie = lambda n, v, **kw: sent.update(name=n, **kw)
    Base.set_state_cookie(handler, "assistant-slack", "{}")
    assert sent["name"] == name and sent["path"] == "/" and sent["secure"] == (protocol == "https")


def test_the_hub_sign_in_cookie_is_a_host_cookie():
    from jupyterhub.services.auth import HubOAuth

    auth = HubOAuth(api_token="x", cookie_host_prefix_enabled=True)
    assert auth.cookie_name.startswith("__Host-") and auth.cookie_path == "/"


@pytest.mark.parametrize(
    ("name", "value", "kept"),
    [
        ("Set-Cookie", "a=1", None),
        ("Clear-Site-Data", '"cookies"', None),
        ("NEL", "{}", None),
        ("Report-To", "{}", None),
        ("Reporting-Endpoints", 'a="https://x.example/"', None),
        ("Service-Worker-Allowed", "/", None),
        ("Content-Security-Policy-Report-Only", "style-src 'none'", None),
        (
            "Content-Security-Policy",
            "default-src 'self'; report-uri /_assistant/server?action=stop; report-to a",
            "default-src 'self'",
        ),
        ("Content-Security-Policy", "report-uri /x", None),
        ("Content-Type", "text/html", "text/html"),
    ],
)
def test_upstream_headers_that_reach_beyond_the_page_are_dropped(name, value, kept):
    assert response_header(name, value) == kept


async def test_a_control_takes_a_form_post_only():
    handler = object.__new__(ServerPage)
    handler.request = SimpleNamespace(
        method="POST",
        path="/_assistant/server",
        uri="/_assistant/server",
        headers={"Content-Type": "application/csp-report", "Sec-Fetch-Site": "same-origin"},
    )
    handler.hub_auth = SimpleNamespace(get_user=lambda h, sync=True: asyncio.sleep(0))
    with pytest.raises(web.HTTPError) as e:
        await Base.prepare(handler)
    assert e.value.status_code == 415
    handler.request.headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    await Base.prepare(handler)


def test_csp_report_directives_are_dropped_from_every_policy():
    value = "default-src 'self', script-src 'self'; report-uri /_assistant/logout"
    assert (
        response_header("Content-Security-Policy", value) == "default-src 'self', script-src 'self'"
    )


@pytest.mark.parametrize(
    ("callback", "sandboxed"), [(EntraCallback, True), (Callback, True), (ServerPage, False)]
)
def test_a_callback_page_has_an_opaque_origin(callback, sandboxed):
    # The page that opened the sign-in window must not read a code from its URL.
    shown = {}
    handler = SimpleNamespace(
        callback_page=callback.callback_page,
        app_mode=False,
        scheme="",
        request=SimpleNamespace(path="/x", method="GET"),
        conf=SimpleNamespace(page_template=DEFAULT_TEMPLATE),
        set_status=lambda s: None,
        set_header=lambda k, v: shown.__setitem__(k, v),
        finish=lambda body: None,
    )
    Base.page(handler, "Sign-in mismatch", "<p>x</p>", 403)
    csp = shown["Content-Security-Policy"]
    assert csp.startswith("sandbox") is sandboxed and "frame-ancestors 'none'" in csp


async def test_an_unknown_assistant_path_is_a_sandboxed_404():
    assert Reserved.callback_page is True
    with pytest.raises(web.HTTPError) as e:
        await Reserved.prepare(object.__new__(Reserved))
    assert e.value.status_code == 404


@pytest.mark.parametrize("cls", [Base, OAuthCallback])
async def test_the_hub_is_asked_about_a_token_without_blocking(cls):
    asked = []

    async def get_user(handler, sync=True):
        asked.append(sync)

    handler = SimpleNamespace(
        hub_auth=SimpleNamespace(get_user=get_user),
        request=SimpleNamespace(method="GET", path="/", uri="/", headers={}),
        app_mode=False,
        scheme="",
        form_posts_only=True,
    )
    await cls.prepare(handler)
    assert asked == [False]


async def test_a_cookie_request_that_changes_something_is_checked_here_too():
    # JupyterHub 5.0 to 5.4.4 never called check_xsrf_cookie for no-cors requests.
    handler = object.__new__(ServerPage)
    handler.request = SimpleNamespace(
        method="POST",
        path="/_assistant/server",
        uri="/_assistant/server",
        headers={
            "Sec-Fetch-Site": "same-site",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        host="assistant.example",
        protocol="https",
    )
    handler.hub_auth = SimpleNamespace(get_user=lambda h, sync=True: asyncio.sleep(0))
    with pytest.raises(web.HTTPError) as e:
        await Base.prepare(handler)
    assert e.value.status_code == 403


def test_a_forged_log_line_stays_on_one_line(caplog):
    handler = object.__new__(OAuthCallback)
    handler.request = SimpleNamespace(
        method="GET", path="/_assistant/oauth_callback", remote_ip="192.0.2.1"
    )
    with caplog.at_level("WARNING"):
        handler.log_exception(
            web.HTTPError,
            web.HTTPError(400, "oauth error: x\nINFO sign-in complete for root"),
            None,
        )
    assert len(caplog.records) == 1 and "\n" not in caplog.records[0].getMessage()


async def test_a_long_url_is_not_kept_for_a_signed_out_user():
    handler = object.__new__(ServerPage)
    handler.request = SimpleNamespace(method="GET", path="/x", uri="/" + "x" * 3000, headers={})
    handler.hub_auth = SimpleNamespace(get_user=lambda h, sync=True: asyncio.sleep(0))
    with pytest.raises(web.HTTPError) as e:
        await Base.prepare(handler)
    assert e.value.status_code == 414


SECRET = b"fake-cookie-secret"
JDOE = ui_label(SECRET, "jdoe")
SESSIONS = {"s1": ("jdoe", "t", 100.0), "early": ("jdoe", "t", -1.0)}


def ui_handler(
    cookie, model, signed_out=None, open_requests=None, headers=None, path="/", user="jdoe"
):
    handler = object.__new__(OpenCode)
    handler.request = SimpleNamespace(
        protocol="https",
        method="GET",
        headers=httputil.HTTPHeaders(headers or {}),
        path=path,
        host_name=f"{ui_label(SECRET, user)}.ui.example.org",
        connection=SimpleNamespace(set_max_body_size=lambda size: None),
    )
    handler.get_secure_cookie = lambda name, max_age_days=None: (
        cookie if name == "__Host-assistant-ui" else None
    )

    async def user_for_token(token, sync=True):
        return model

    handler.application = SimpleNamespace(
        settings={
            "cookie_secret": SECRET,
            "sessions": dict(SESSIONS),
            "started": 0,
            "signed_out": signed_out or {},
            "open_requests": {} if open_requests is None else open_requests,
            "max_body_size": 16 << 20,
            "bodies_held": {},
            "hub_auth": SimpleNamespace(
                user_for_token=user_for_token,
                access_scopes={"access:services!service=assistant"},
                check_scopes=lambda required, m: required & set(m["scopes"]),
            ),
        }
    )
    return handler


ALLOWED = {"name": "jdoe", "scopes": ["access:services!service=assistant"]}


@pytest.mark.parametrize(
    ("cookie", "model", "signed_out", "kept"),
    [
        (b"s1", ALLOWED, {}, True),
        (None, ALLOWED, {}, False),
        (b"unknown", ALLOWED, {}, False),
        (b"s1", None, {}, False),
        (b"s1", {**ALLOWED, "name": "jroe"}, {}, False),
        (b"s1", {**ALLOWED, "scopes": []}, {}, False),
        (b"s1", ALLOWED, {"jdoe": 200}, False),
        # minted before this router started
        (b"early", ALLOWED, {}, False),
    ],
)
async def test_the_web_ui_session_is_the_users_only_while_it_holds(cookie, model, signed_out, kept):
    session = await OpenCode.session(ui_handler(cookie, model, signed_out))
    assert (session == ("jdoe", "t")) is kept


async def test_a_session_counts_only_on_the_users_own_host_name():
    assert await OpenCode.session(ui_handler(b"s1", ALLOWED, user="jroe")) is None


async def test_only_a_get_counts_as_a_websocket():
    cookie = b"s1"
    handler = ui_handler(cookie, ALLOWED, None, {}, {"Upgrade": "websocket"})
    handler.request.method = "POST"
    with pytest.raises(web.HTTPError):  # a cross-site POST; counted first
        await OpenCode.prepare(handler)
    assert handler.is_websocket is False


KINDS = {
    "request": ("/api/session", {}),
    "asset": ("/_assets/app-DjxFocsj.js", {}),
    "websocket": ("/pty/connect", {"Upgrade": "websocket"}),
}


@pytest.mark.parametrize("kind", KINDS)
async def test_one_user_can_hold_only_so_many_connections(kind):
    from n2snassistant.router.handlers import (
        ASSETS_PER_USER,
        REQUESTS_PER_USER,
        WEBSOCKETS_PER_USER,
    )

    cookie = b"s1"
    path, headers = KINDS[kind]
    limit = {
        "request": REQUESTS_PER_USER,
        "asset": ASSETS_PER_USER,
        "websocket": WEBSOCKETS_PER_USER,
    }[kind]

    class Open:  # an open request; hashable, as the handlers are
        def __init__(self, kind):
            self.kind = kind

    # Open ones of the other kinds do not count against this one.
    others = {Open(k) for k in KINDS if k != kind for _ in range(limit + 1)}
    held = {Open(kind) for _ in range(limit - 1)}
    open_requests = {"jdoe": others | held, "jroe": {Open(kind)}}
    await OpenCode.prepare(ui_handler(cookie, ALLOWED, None, open_requests, headers, path))
    with pytest.raises(web.HTTPError) as e:
        await OpenCode.prepare(ui_handler(cookie, ALLOWED, None, open_requests, headers, path))
    assert e.value.status_code == 429


@pytest.mark.parametrize(
    ("method", "path", "headers", "kind"),
    [
        ("GET", "/_assets/a.css", {}, "asset"),
        ("GET", "/_assetsx/a.css", {}, "request"),
        ("GET", "/api/_assets/a.css", {}, "request"),
        ("POST", "/_assets/a.css", {}, "request"),
        ("GET", "/_assets/a.css", {"Upgrade": "websocket"}, "websocket"),
    ],
)
async def test_only_a_get_of_an_asset_counts_as_one(method, path, headers, kind):
    cookie = b"s1"
    handler = ui_handler(
        cookie, ALLOWED, None, {}, {"Sec-Fetch-Site": "same-origin", **headers}, path
    )
    handler.request.method = method
    await OpenCode.prepare(handler)
    assert handler.kind == kind


def enter_handler(ticket, nonce, tickets, user="jdoe", sessions=None, earlier=None):
    sent = {}
    handler = object.__new__(Enter)
    handler.request = SimpleNamespace(
        protocol="https", host_name=f"{ui_label(SECRET, user)}.ui.example.org"
    )
    handler.application = SimpleNamespace(
        settings={
            "assistant": SimpleNamespace(public_url="https://assistant.example.org"),
            "tickets": tickets,
            "cookie_secret": SECRET,
            "sessions": {} if sessions is None else sessions,
        }
    )
    handler.get_argument = lambda name, default="": {"ticket": ticket}.get(name, default)
    handler.get_secure_cookie = lambda name, max_age_days=None: (
        nonce if name.endswith("-nonce") else earlier
    )
    handler.clear_cookie = lambda *a, **k: None
    handler.set_secure_cookie = lambda name, value, **kw: sent.update(cookie=name, value=value)
    handler.set_header = lambda k, v: sent.setdefault("headers", {}).update({k: v})
    handler.redirect = lambda url: sent.update(to=url)
    Enter.get(handler)
    return sent


async def test_one_user_has_only_a_few_hand_offs_under_way():
    from n2snassistant.router.handlers import NEXT_MAX, TICKETS_PER_USER

    tickets = {"theirs": ("jroe", "t", "/", time.monotonic() + 60, "b", 1.0)}
    shown = {}

    async def ready(next_url=""):
        return True

    def open_once(next_url, at=JDOE):
        handler = object.__new__(Open)
        handler._current_user = {"name": "jdoe"}
        handler.hub_auth = SimpleNamespace(get_token=lambda h: "t")
        handler.application = SimpleNamespace(
            settings={
                "tickets": tickets,
                "cookie_secret": SECRET,
                "assistant": SimpleNamespace(ui_url="https://ui.example.org"),
            }
        )
        handler.signed_out_here = lambda: False
        handler.ensure_ready = ready
        args = {"next": next_url, "bind": "a" * 64, "at": at}
        handler.get_argument = lambda name, default="": args.get(name, default)
        handler.redirect = lambda url: shown.update(to=url)
        return Open.get.__wrapped__(handler)

    mine = f"https://{ui_label(SECRET, 'jdoe')}.ui.example.org/_assistant/enter?"
    # A nonce made on another host name: the hand-off starts again on jdoe's own.
    await open_once("/x", at=ui_label(SECRET, "jroe"))
    assert shown["to"] == mine + "next=%2Fx" and "theirs" in tickets and len(tickets) == 1
    for _ in range(TICKETS_PER_USER + 3):
        await open_once("/x")
    assert shown["to"].startswith(mine + "ticket=")
    mine = [e for e in tickets.values() if e[0] == "jdoe"]
    assert len(mine) == TICKETS_PER_USER and "theirs" in tickets
    await open_once("/" + "y" * NEXT_MAX)
    assert max(tickets.values(), key=lambda e: e[3])[2] == "/"


def test_a_ticket_works_once_only_in_the_browser_that_asked_for_it():
    bind = hashlib.sha256(b"n0nce").hexdigest()

    def tickets():
        return {
            "good": ("jdoe", "t", "/x", time.monotonic() + 60, bind, 100.0),
            "old": ("jdoe", "t", "/x", time.monotonic() - 1, bind, 100.0),
        }

    shared, sessions = tickets(), {}
    sent = enter_handler("good", b"n0nce", shared, sessions=sessions)
    # A new session starts with nothing the browser kept for the host name.
    assert sent.pop("headers")["Clear-Site-Data"] == '"cache"'
    # The browser holds an id only; the Hub token stays with the router.
    sid = sent.pop("value")
    assert sent == {"cookie": "__Host-assistant-ui", "to": "/x"}
    assert sessions == {sid: ("jdoe", "t", 100.0)}
    # On another user's host name: refused.
    sent = enter_handler("good", b"n0nce", tickets(), user="jroe")
    assert sent == {"to": "https://assistant.example.org/"}
    # Again, expired, or in another browser (no nonce, or another one): refused.
    for ticket, nonce, store in (
        ("good", b"n0nce", shared),
        ("old", b"n0nce", tickets()),
        ("good", None, tickets()),
        ("good", b"other", tickets()),
    ):
        sent = enter_handler(ticket, nonce, store)
        assert sent == {"to": "https://assistant.example.org/"}


def test_a_hand_off_starts_on_the_web_ui_host_with_a_nonce():
    sent = enter_handler("", None, {})
    assert sent["cookie"] == "__Host-assistant-ui-nonce"
    to = urllib.parse.urlparse(sent["to"])
    query = urllib.parse.parse_qs(to.query)
    assert to.netloc == "assistant.example.org" and to.path == "/_assistant/open"
    assert query["next"] == ["/"] and len(query["bind"][0]) == 64
    assert query["at"] == [ui_label(SECRET, "jdoe")]


@pytest.mark.parametrize("cls", [ServerPage, OAuthCallback])
async def test_the_routers_host_name_takes_no_websocket(cls):
    # JupyterHub reads ?token= on a WebSocket handshake whatever allow_token_in_url says.
    handler = object.__new__(cls)
    handler.request = SimpleNamespace(
        method="GET", uri="/", headers={"Sec-Fetch-Mode": "websocket"}
    )
    handler.hub_auth = SimpleNamespace(get_user=lambda h, sync=True: asyncio.sleep(0))
    with pytest.raises(web.HTTPError) as e:
        await cls.prepare(handler)
    assert e.value.status_code == 400


async def test_after_sign_out_open_asks_instead_of_signing_in():
    shown = {}
    handler = object.__new__(Open)
    handler.signed_out_here = lambda: True
    handler.signed_out_page = lambda next_url="": shown.update(next=next_url)
    handler.get_argument = lambda name, default="": {"next": "/x"}.get(name, default)
    handler.ensure_ready = lambda: pytest.fail("no sign-in after Sign out")
    handler._current_user = {"name": "jdoe"}
    await Open.get.__wrapped__(handler)
    assert shown == {"next": "/x"}


class StartHub:
    server_name = "oc"

    def __init__(self, state):
        self.state, self.started = state, []

    async def user_model(self, name, token):
        return {}

    def server_state(self, model):
        return self.state

    async def start_server(self, name, token, options):
        self.started.append(name)


def start_handler(cls, state, next_url=""):
    shown = {}
    handler = object.__new__(cls)
    handler._current_user = {"name": "jdoe"}
    handler.hub_auth = SimpleNamespace(get_token=lambda h: "t")
    handler.application = SimpleNamespace(
        settings={
            "hub": StartHub(state),
            "assistant": SimpleNamespace(spawn_options={}, signin=False),
            "signin_again": {},
        }
    )
    handler.signed_out_here = lambda: False
    handler.page = lambda title, body, code=200, **kw: shown.update(title=title, body=body)
    handler.redirect = lambda url: shown.update(to=url)
    handler.get_body_argument = lambda name, default="": next_url if name == "next" else default
    handler._cookie = lambda name: (name, True)
    handler.clear_cookie = lambda *a, **kw: None
    return handler, shown


async def test_a_page_load_never_starts_a_stopped_server():
    handler, shown = start_handler(SignIn, "stopped")
    assert await handler.ensure_ready("/x") is False
    assert handler.hub.started == []
    assert shown["title"] == "OpenCode is stopped"
    assert '<form class="starts" method="post" action="/_assistant/signin">' in shown["body"]
    assert 'name="next" value="/x"' in shown["body"]


@pytest.mark.parametrize(("state", "started"), [("stopped", ["jdoe"]), ("running", [])])
async def test_the_users_own_post_starts_the_server(state, started):
    handler, shown = start_handler(SignIn, state, next_url="/x")
    await SignIn.post(handler)
    assert handler.hub.started == started
    assert shown["to"] == "/_assistant/open?" + urllib.parse.urlencode({"next": "/x"})


async def test_a_start_without_a_hub_session_signs_in_first():
    handler, shown = start_handler(SignIn, "stopped")
    handler._current_user = None
    await SignIn.post(handler)
    assert shown == {"to": "/_assistant/signin"} and handler.hub.started == []


@pytest.mark.parametrize(("status", "forgotten"), [(101, True), (200, False)])
def test_a_closed_http_request_keeps_its_slot_until_it_is_finished(status, forgotten):
    handler = object.__new__(OpenCode)
    handler.user_name = "jdoe"
    handler.is_websocket = status == 101
    handler.get_status = lambda: status
    handler.application = SimpleNamespace(settings={"open_requests": {"jdoe": {handler}}})
    handler.on_close()
    assert (handler not in handler.settings["open_requests"]["jdoe"]) is forgotten


@pytest.mark.parametrize(("status", "kept"), [(101, True), (400, False), (200, False)])
def test_a_request_is_kept_for_sign_out_only_while_it_is_open(status, kept):
    handler = object.__new__(OpenCode)
    handler.user_name = "jdoe"
    handler.is_websocket = True
    handler.get_status = lambda: status
    handler.application = SimpleNamespace(settings={"open_requests": {"jdoe": {handler}}})
    handler.on_finish()
    assert (handler in handler.settings["open_requests"]["jdoe"]) is kept


def test_a_websocket_closed_before_open_finished_is_cleaned_up():
    closed = []
    handler = object.__new__(OpenCode)
    handler.user_name = "jdoe"
    handler.relay = SimpleNamespace(close=lambda: closed.append("relay"))
    handler.application = SimpleNamespace(settings={"open_requests": {"jdoe": {handler}}})
    handler.on_connection_close = lambda: None
    handler.on_ws_connection_close(1006, "")
    assert closed == ["relay"] and handler not in handler.settings["open_requests"]["jdoe"]


def test_sign_out_marks_a_waiting_request_ended_and_closes_its_relay():
    closed = []
    handler = object.__new__(OpenCode)
    handler.relay = SimpleNamespace(close=lambda: closed.append("relay"))
    handler.ws_connection = None
    handler.request = SimpleNamespace(
        connection=SimpleNamespace(close=lambda: closed.append("conn"))
    )
    handler.end()
    assert handler.ended and closed == ["relay", "conn"]


@pytest.mark.parametrize("cls", [EntraCallback, Callback])
async def test_a_callback_after_sign_out_asks_instead(cls):
    shown = {}
    handler = object.__new__(cls)
    handler.pop_state_cookie = lambda name: b'{"state": "s", "user": "jdoe"}'
    handler.signed_out_here = lambda: True
    handler.redirect = lambda url: shown.update(to=url)
    handler._current_user = {"name": "jdoe"}
    args = ("github",) if cls is Callback else ()
    await cls.get.__wrapped__(handler, *args)
    # Asked on the unsandboxed Sign in page, without the code in the address.
    assert shown == {"to": "/_assistant/signin"}


@pytest.mark.parametrize(
    ("signed_out", "again", "cookie", "asks"),
    [(200, 0, None, True), (200, 300, None, False), (0, 0, b"1", True), (0, 0, None, False)],
)
def test_the_router_remembers_a_sign_out_for_every_browser(signed_out, again, cookie, asks):
    handler = object.__new__(ServerPage)
    handler._current_user = {"name": "jdoe"}
    handler.request = SimpleNamespace(protocol="https")
    handler.application = SimpleNamespace(
        settings={"signed_out": {"jdoe": signed_out}, "signin_again": {"jdoe": again}}
    )
    handler.get_secure_cookie = lambda name, max_age_days=None: cookie
    assert handler.signed_out_here() is asks


async def serve_raw(reply: bytes):
    """A backend that sends `reply` as it is and closes the connection."""

    async def handle(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(reply)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"


async def test_an_asset_cut_short_is_not_finished_as_if_whole():
    server, url = await serve_raw(
        b"HTTP/1.1 200 OK\r\nContent-Type: text/css\r\nContent-Length: 100\r\n\r\nabcdefghij"
    )
    handler = FakeHandler()
    try:
        await proxy.proxy_http(handler, url, "t", cache=True)
    finally:
        server.close()
    # The browser already has the 200 and the caching header; it must see the
    # connection break, or the partial file would be kept for a year.
    assert handler.headers["Cache-Control"] == proxy.ASSET_CACHE
    assert handler.out == b"abcdefghij"
    assert handler.closed and not handler.finished


async def test_a_backend_that_is_not_there_is_answered_502():
    sock, port = bind_unused_port()
    sock.close()
    handler = FakeHandler()
    with pytest.raises(web.HTTPError) as e:
        await proxy.proxy_http(handler, f"http://127.0.0.1:{port}/", "t")
    assert e.value.status_code == 502
    assert not handler.closed


def test_each_user_has_a_host_name_of_their_own_that_names_nobody():
    jdoe = ui_label(SECRET, "jdoe")
    assert jdoe == ui_label(SECRET, "jdoe") and len(jdoe) == 20
    assert re.fullmatch(r"[a-z2-7]{20}", jdoe) and "jdoe" not in jdoe
    assert jdoe != ui_label(SECRET, "jroe") and jdoe != ui_label(b"another-secret", "jdoe")


def test_one_user_holds_only_so_many_sessions_and_none_too_old():
    from n2snassistant.router.handlers import SESSIONS_PER_USER, UI_SESSION_DAYS

    bind = hashlib.sha256(b"n0nce").hexdigest()
    old = time.time() - UI_SESSION_DAYS * 86400 - 1
    now = time.time()
    sessions = {f"s{n}": ("jdoe", "t", now - 100 + n) for n in range(SESSIONS_PER_USER)}
    sessions |= {"stale": ("jroe", "t", old), "theirs": ("jroe", "t", time.time())}
    ticket = {"good": ("jdoe", "t", "/", time.monotonic() + 60, bind, time.time())}
    sent = enter_handler("good", b"n0nce", ticket, sessions=sessions)
    mine = [sid for sid, e in sessions.items() if e[0] == "jdoe"]
    assert len(mine) == SESSIONS_PER_USER and sent["value"] in mine and "s0" not in mine
    assert "stale" not in sessions and "theirs" in sessions


def test_sign_out_forgets_the_users_sessions():
    handler = object.__new__(Base)
    handler._current_user = {"name": "jdoe"}
    sessions = {"a": ("jdoe", "t", 1.0), "b": ("jroe", "t", 1.0)}
    handler.application = SimpleNamespace(settings={"sessions": sessions, "open_requests": {}})
    handler.end_open_requests()
    assert sessions == {"b": ("jroe", "t", 1.0)}


@pytest.mark.parametrize(
    ("headers", "to"),
    [
        (
            {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"},
            "https://assistant.example.org/_assistant/open?next=%2Fs%2Fx%3Fa%3D1",
        ),
        ({"Accept": "*/*"}, None),
    ],
)
def test_the_bare_web_ui_host_sends_a_page_load_on_through_open(headers, to):
    from n2snassistant.router.handlers import UiHome

    handler = object.__new__(UiHome)
    handler.request = SimpleNamespace(
        protocol="https", query="a=1&token=x", headers=httputil.HTTPHeaders(headers)
    )
    handler.application = SimpleNamespace(
        settings={"assistant": SimpleNamespace(public_url="https://assistant.example.org")}
    )
    sent = {"cleared": []}
    handler.redirect = lambda url: sent.update(to=url)
    handler.clear_cookie = lambda name, **kw: sent["cleared"].append(name)
    handler.set_header = lambda k, v: sent.update({k: v})
    if to is None:
        with pytest.raises(web.HTTPError):
            UiHome.get(handler, "s/x")
    else:
        UiHome.get(handler, "s/x")
        assert sent["to"] == to
        # What versions that served every user here left behind goes.
        assert sent["cleared"] == ["__Host-assistant-ui", "__Host-assistant-ui-nonce"]
        assert sent["Clear-Site-Data"] == '"storage"'


def test_a_new_hand_off_replaces_the_browsers_own_session():
    bind = hashlib.sha256(b"n0nce").hexdigest()
    sessions = {"mine": ("jdoe", "t", time.time()), "other": ("jdoe", "t", time.time())}
    ticket = {"good": ("jdoe", "t", "/", time.monotonic() + 60, bind, time.time())}
    sent = enter_handler("good", b"n0nce", ticket, sessions=sessions, earlier=b"mine")
    assert set(sessions) == {"other", sent["value"]}


# The router's script for OpenCode's touch composer bar: added to a web UI page
# load before OpenCode's own scripts, and nothing else changed.

TOUCH_PAGE = (
    b"<!doctype html><html><head><meta charset=utf-8>"
    b'<script id="oc-theme-preload-script">1</script>'
    b'<script type="module" src="/_assets/index.js"></script></head><body></body></html>'
)


async def html_backend(status=b"200 OK", headers=b"Content-Type: text/html\r\n", body=TOUCH_PAGE):
    """A backend that sends one reply and keeps the request it was sent."""
    seen = []

    async def handle(reader, writer):
        seen.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(
            b"HTTP/1.1 "
            + status
            + b"\r\n"
            + headers
            + b"Content-Length: %d\r\n\r\n" % len(body)
            + body
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/", seen


async def fetch_page(inject, **reply):
    server, url, seen = await html_backend(**reply)
    handler = FakeHandler()
    handler.request.headers.add("Accept-Encoding", "gzip")
    try:
        await proxy.proxy_http(handler, url, "t", inject=inject)
    finally:
        server.close()
    assert handler.finished
    return handler, seen[0]


async def test_a_page_load_gets_the_script_once_before_the_pages_own():
    handler, sent = await fetch_page(TOUCH_FIX_TAG)
    assert handler.out.count(TOUCH_FIX_TAG) == 1
    assert handler.out == TOUCH_PAGE.replace(b"<script", TOUCH_FIX_TAG + b"<script", 1)
    # Asked for uncompressed, and written whole with its new length.
    assert b"accept-encoding" not in sent.lower()
    assert len(handler.writes) == 1
    assert handler.headers["Content-Length"] == len(handler.out)


async def test_a_page_with_the_script_waits_for_the_browser_like_any_reply():
    server, url, _ = await html_backend()
    gate = asyncio.get_running_loop().create_future()
    handler = FakeHandler(gate)
    try:
        proxied = asyncio.ensure_future(proxy.proxy_http(handler, url, "t", inject=TOUCH_FIX_TAG))
        await asyncio.sleep(0.2)
        assert TOUCH_FIX_TAG in handler.out and not handler.finished
        gate.set_result(None)
        await asyncio.wait_for(proxied, 5)
    finally:
        server.close()
    assert handler.finished


async def test_a_page_with_the_script_for_a_browser_that_has_gone_is_not_finished():
    server, url, _ = await html_backend()
    gone = asyncio.get_running_loop().create_future()
    gone.set_exception(iostream.StreamClosedError())
    handler = FakeHandler(gone)
    try:
        await asyncio.wait_for(proxy.proxy_http(handler, url, "t", inject=TOUCH_FIX_TAG), 5)
    finally:
        server.close()
    assert not handler.finished


@pytest.mark.parametrize(
    "reply",
    [
        {"headers": b"Content-Type: application/json\r\n", "body": b'{"<script": 1}'},
        {"status": b"404 Not Found"},
        {"headers": b"Content-Type: text/html\r\nContent-Encoding: gzip\r\n"},
        {"body": TOUCH_PAGE + b" " * proxy.INJECT_MAX},
    ],
)
async def test_any_other_reply_is_relayed_unchanged(reply):
    handler, _ = await fetch_page(TOUCH_FIX_TAG, **reply)
    assert handler.out == reply.get("body", TOUCH_PAGE)


async def test_without_inject_the_page_and_the_request_are_untouched():
    handler, sent = await fetch_page(None)
    assert handler.out == TOUCH_PAGE and b"accept-encoding: gzip" in sent.lower()


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        (b"<head></head>", b"<head>T</head>"),
        (b"<HEAD><SCRIPT>", b"<HEAD>T<SCRIPT>"),
        (b"<p>no head</p>", b"<p>no head</p>"),
        (b"<!-- <script> --><head><script>", b"<!-- <script> --><head>T<script>"),
        (b"<!-- </head> --><head></head>", b"<!-- </head> --><head>T</head>"),
        (b"<head><scripts-list><script>", b"<head><scripts-list>T<script>"),
        (b"<!-- unclosed <script>", b"<!-- unclosed <script>"),
    ],
)
def test_the_script_goes_before_the_first_script_else_the_end_of_head(page, expected):
    assert proxy.with_script(page, b"T") == expected


def test_the_script_narrows_the_queries_opencode_uses():
    # The web UI builds checked ask exactly these for the touch composer bar
    # and dialogs: index-mjZ1NlsZ.js (2.5, December 2026) the first, 2.6.6
    # (initialPointer in the opencode-web snippet) the other two. A new build
    # must be checked again: if they change, the script stops working without
    # a sign.
    assert TOUCH_QUERIES == (
        "(hover: none) and (pointer: coarse)",
        "(hover: none)",
        "(pointer: coarse)",
    )
    assert f"const QUERIES = {json.dumps(list(TOUCH_QUERIES))};" in TOUCH_FIX
    assert "(not ((any-pointer: fine) and (any-hover: hover)))" in TOUCH_FIX
    # The choice from the Server page's links, kept per browser.
    assert 'url.searchParams.get("assistant-touch-bar")' in TOUCH_FIX
    assert 'url.searchParams.delete("assistant-touch-bar")' in TOUCH_FIX
