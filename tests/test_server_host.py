"""With the Hub's subdomain_host its proxy routes each user's server by Host: the
router learns the host name from the Hub API and sends it on every call, page,
stream and WebSocket, still connecting to the proxy itself."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from tornado import httputil

from n2snassistant.router import proxy
from n2snassistant.router.hub import HubClient

HOST = "abcd.hub.example.org"


def user_model(url=None):
    servers = {} if url is None else {"oc": {"url": url, "ready": True}}
    return {"name": "jdoe", "servers": servers}


class FakeHTTP:
    """Answers every request with `body` (JSON) and keeps the requests."""

    def __init__(self, body=None):
        self.body = b"" if body is None else json.dumps(body).encode()
        self.requests = []

    async def fetch(self, req):
        self.requests.append(req)
        return SimpleNamespace(body=self.body)


def client(model):
    hub = HubClient("http://hub.example.org/hub/api", "https://proxy.example.org", "oc")
    hub.http = FakeHTTP(model)
    hub.server_http = FakeHTTP()
    return hub


@pytest.mark.parametrize(
    ("model", "host"),
    [
        (user_model(f"https://{HOST}/user/jdoe/oc/"), HOST),
        (user_model("/user/jdoe/oc/"), ""),
        (user_model(), None),
    ],
)
async def test_the_host_comes_from_the_servers_url_in_the_user_model(model, host):
    hub = client(model)
    hub.server_hosts["jdoe"] = "old.hub.example.org"
    await hub.user_model("jdoe", "t")
    assert hub.server_hosts.get("jdoe") == host


@pytest.mark.parametrize(
    ("url", "sent"), [(f"https://{HOST}/user/jdoe/oc/", HOST), ("/user/jdoe/oc/", None)]
)
async def test_a_call_to_the_users_server_names_its_host_and_goes_to_the_proxy(url, sent):
    hub = client(user_model(url))
    await hub.server_api("jdoe", "t", "/assistant/status")
    [req] = hub.server_http.requests
    assert req.url == "https://proxy.example.org/user/jdoe/oc/assistant/status"
    assert req.headers.get("Host") == sent


async def test_the_hub_is_asked_once_when_the_host_is_not_known_yet():
    hub = client(user_model("/user/jdoe/oc/"))
    assert await hub.server_host("jdoe", "t") == ""
    assert await hub.server_host("jdoe", "t") == ""
    assert len(hub.http.requests) == 1


def request():
    return SimpleNamespace(
        method="GET",
        body=b"",
        headers=httputil.HTTPHeaders({"Host": "ui.example.org"}),
        remote_ip="192.0.2.1",
        protocol="https",
        host="ui.example.org",
    )


@pytest.mark.parametrize(("host", "sent"), [(HOST, HOST), ("", None)])
def test_forwarded_headers_name_the_users_host_when_known(host, sent):
    # Never the browser's own Host: without one the client names the proxy.
    headers = proxy._forward_headers(request(), "t", host=host)
    assert headers.get("Host") == sent
    assert headers["X-Forwarded-Host"] == "ui.example.org"


async def backend():
    """A backend that keeps each request's head and answers 404."""
    heads = []

    async def handle(reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        heads.append(httputil.HTTPHeaders.parse(head.split("\r\n", 1)[1]))
        writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1], heads


class Handler:
    def __init__(self):
        self.request = request()
        self.request.connection = SimpleNamespace(close=lambda: None)

    def set_status(self, status, reason=None):
        pass

    def clear_header(self, _):
        pass

    def set_header(self, name, value):
        pass

    def finish(self):
        pass


@pytest.mark.parametrize("host", [HOST, ""])
async def test_a_page_and_a_websocket_reach_the_proxy_with_the_users_host(host):
    server, port, heads = await backend()
    try:
        await proxy.proxy_http(Handler(), f"http://127.0.0.1:{port}/x", "t", host=host)
        with pytest.raises(Exception):  # noqa: B017 - the backend refuses the upgrade
            await proxy.WebSocketRelay(Handler()).connect(
                f"ws://127.0.0.1:{port}/x", "t", None, host=host
            )
    finally:
        server.close()
    assert [h["Host"] for h in heads] == [host or f"127.0.0.1:{port}"] * 2
