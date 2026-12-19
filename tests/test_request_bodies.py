"""A request body is read only after sign-in: Tornado holds a body in memory
before prepare() runs, so every handler but the web UI gets a small limit and
the web UI reserves each body's size first (OpenCode.hold_body)."""

import asyncio
from types import SimpleNamespace

import pytest
from tornado import web
from tornado.httpserver import HTTPServer
from tornado.testing import bind_unused_port

from n2snassistant.router import handlers
from n2snassistant.router.app import UNCHECKED_BODY_MAX
from n2snassistant.router.handlers import BODY_PER_USER, BODY_TOTAL, OpenCode

MAX_BODY = 1 << 20


class SignedIn(OpenCode):
    """The web UI handler with the session decided by a test header."""

    async def session(self):
        self.settings["seen"].append(self)
        if self.request.headers.get("X-Test-Wait"):
            await self.settings["gate"].wait()
        return ("jdoe", "t") if self.request.headers.get("X-Test-User") else None


class Form(web.RequestHandler):
    def post(self):
        self.write(b"read %d" % len(self.request.body))


@pytest.fixture
async def router(monkeypatch):
    sent = []

    async def proxy_http(handler, url, token, *, body=None, **kwargs):
        sent.append(body)
        handler.finish(b"ok")

    async def server_host(user, token):
        return ""

    monkeypatch.setattr(handlers, "proxy_http", proxy_http)
    settings = {
        "open_requests": {},
        "bodies_held": {},
        "seen": [],
        "gate": asyncio.Event(),
        "max_body_size": MAX_BODY,
        "assistant": SimpleNamespace(validate_cert=True),
        "hub": SimpleNamespace(
            server_url=lambda user, path: "http://backend" + path, server_host=server_host
        ),
    }
    app = web.Application([("/form", Form), ("/(.*)", SignedIn)], **settings)
    sock, port = bind_unused_port()
    server = HTTPServer(app, max_body_size=UNCHECKED_BODY_MAX)
    server.add_sockets([sock])
    yield SimpleNamespace(port=port, settings=app.settings, sent=sent)
    server.stop()


async def send(port, head: str, body: bytes = b"") -> bytes:
    """Send a request's headers (and `body`) and read the reply."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(head.encode().replace(b"\n", b"\r\n") + b"\r\n" + body)
    await writer.drain()
    try:
        return await asyncio.wait_for(reader.read(4096), 5)
    finally:
        writer.close()


def post(path, length, user=False, extra=""):
    return (
        f"POST {path} HTTP/1.1\nHost: x\nSec-Fetch-Site: same-origin\n"
        f"Content-Length: {length}\n" + ("X-Test-User: 1\n" if user else "") + extra
    )


async def test_a_large_body_is_refused_before_it_is_read_by_any_other_handler(router):
    # Only the headers go out: the refusal must not wait for the body.
    reply = await send(router.port, post("/form", MAX_BODY))
    assert reply.startswith(b"HTTP/1.1 400")


async def test_a_small_form_post_is_still_read(router):
    reply = await send(router.port, post("/form", 10), b"x" * 10)
    assert reply.startswith(b"HTTP/1.1 200") and reply.endswith(b"read 10")


async def test_the_web_ui_refuses_a_body_without_a_session_before_reading_it(router):
    reply = await send(router.port, post("/api/x", MAX_BODY))
    assert reply.startswith(b"HTTP/1.1 403")
    assert router.sent == [] and router.settings["open_requests"] == {}


async def test_a_signed_in_body_above_the_unchecked_limit_reaches_the_backend(router):
    body = b"y" * (UNCHECKED_BODY_MAX * 4)
    reply = await send(router.port, post("/api/x", len(body), user=True), body)
    assert reply.startswith(b"HTTP/1.1 200")
    assert router.sent == [body]
    assert router.settings["bodies_held"] == {}
    assert router.settings["open_requests"]["jdoe"] == set()


@pytest.mark.parametrize(
    ("head", "status"),
    [
        (post("/api/x", MAX_BODY + 1, user=True), b"413"),
        (
            "POST /api/x HTTP/1.1\nHost: x\nSec-Fetch-Site: same-origin\nX-Test-User: 1\n"
            "Transfer-Encoding: chunked\n",
            b"411",
        ),
        (post("/api/x", "-1", user=True), b"400"),
    ],
)
async def test_a_body_whose_size_is_not_known_and_allowed_is_refused(router, head, status):
    reply = await send(router.port, head)
    assert reply.startswith(b"HTTP/1.1 " + status)
    assert router.sent == [] and router.settings["bodies_held"] == {}


@pytest.mark.parametrize(
    ("held", "status"),
    [
        ({"jdoe": BODY_PER_USER - 10}, b"429"),
        ({"jroe": BODY_TOTAL - 10}, b"503"),
    ],
)
async def test_bodies_held_at_once_have_a_budget(router, held, status):
    router.settings["bodies_held"].update(held)
    reply = await send(router.port, post("/api/x", 100, user=True))
    assert reply.startswith(b"HTTP/1.1 " + status)
    assert router.settings["bodies_held"] == held


async def until(check):
    for _ in range(250):
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("not reached")


async def test_a_browser_that_leaves_during_the_body_gives_back_its_slot_and_budget(router):
    _, writer = await asyncio.open_connection("127.0.0.1", router.port)
    writer.write(post("/api/x", 1000, user=True).encode().replace(b"\n", b"\r\n") + b"\r\n")
    writer.write(b"z" * 10)
    await writer.drain()
    await until(lambda: router.settings["bodies_held"] == {"jdoe": 1000})
    writer.close()
    await until(
        lambda: (
            router.settings["bodies_held"] == {}
            and not router.settings["open_requests"].get("jdoe")
        )
    )
    # Tornado stops waiting for the rest of the body, so the handler ends.
    (handler,) = router.settings["seen"]
    await until(lambda: handler.request._body_future.done())
    assert router.sent == []


async def test_a_browser_that_leaves_while_sign_in_is_checked_is_not_kept(router):
    _, writer = await asyncio.open_connection("127.0.0.1", router.port)
    head = post("/api/x", 1000, user=True, extra="X-Test-Wait: 1\n")
    writer.write(head.encode().replace(b"\n", b"\r\n") + b"\r\n")
    await writer.drain()
    await until(lambda: router.settings["seen"])
    writer.close()
    (handler,) = router.settings["seen"]
    # Tornado watches for a close only once it reads the body, after prepare():
    # so prepare() finishes and reserves the body, and the close is seen then.
    router.settings["gate"].set()
    await until(
        lambda: (
            handler.request._body_future.done()
            and router.settings["bodies_held"] == {}
            and not router.settings["open_requests"].get("jdoe")
        )
    )
    assert handler.reading, "prepare() did not get as far as reserving the body"
