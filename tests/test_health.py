"""/_assistant/health answers the router's version, without sign-in, on every
host name kind the balancers check."""

import json

import pytest
from tornado.httpclient import AsyncHTTPClient
from tornado.httpserver import HTTPServer
from tornado.testing import bind_unused_port

from n2snassistant import __version__
from n2snassistant.router.app import make_app, parse_args
from n2snassistant.router.handlers import ui_label


@pytest.fixture
async def router(monkeypatch):
    monkeypatch.setenv("JUPYTERHUB_API_TOKEN", "fake-api-token")
    args = parse_args(
        [
            "--public-url=https://assistant.example.org",
            "--ui-url=https://ui.example.org",
            "--hub-url=https://hub.example.org",
            "--hub-api-url=https://hub.example.org/hub/api",
        ]
    )
    app = make_app(args)
    sock, port = bind_unused_port()
    server = HTTPServer(app)
    server.add_sockets([sock])
    yield app, port
    server.stop()


@pytest.mark.parametrize("kind", ["router", "ui", "user"])
async def test_the_health_check_names_the_version_on_every_host_name(router, kind):
    app, port = router
    host = {
        "router": "assistant.example.org",
        "ui": "ui.example.org",
        "user": f"{ui_label(app.settings['cookie_secret'], 'jdoe')}.ui.example.org",
    }[kind]
    client = AsyncHTTPClient(force_instance=True)
    try:
        r = await client.fetch(
            f"http://127.0.0.1:{port}/_assistant/health",
            headers={"Host": host},
            raise_error=False,
        )
    finally:
        client.close()
    assert r.code == 200
    assert r.headers["Content-Type"].startswith("application/json")
    assert json.loads(r.body) == {"status": "ok", "version": __version__}
