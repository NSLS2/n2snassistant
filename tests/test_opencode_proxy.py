import asyncio
import logging
import os
import socket
from types import SimpleNamespace
from unittest import mock

import pytest
from aiohttp import web
from tornado.httputil import HTTPHeaders
from tornado.web import HTTPError

from n2snassistant.server import launch, opencode, settings
from n2snassistant.server.holder import proxy_shown
from n2snassistant.server.opencode import OpenCodeProxyHandler, backend_origin, listener_uids

TOKEN = "/user/jo/oc/opencode/api/experimental/persistent-pty/pty_1/connect-token"


def headers():
    return HTTPHeaders({"Origin": "https://assistant.example", "Host": "hub.example"})


def test_the_terminal_ticket_request_names_the_sandbox_as_origin_and_host():
    h = headers()
    backend_origin(h, TOKEN, "127.1.2.1", 8123)
    assert h["Origin"] == "http://127.1.2.1:8123" and h["Host"] == "127.1.2.1:8123"


def test_the_terminal_websocket_gets_the_same_origin_and_host():
    h = headers()
    backend_origin(
        h, "/user/jo/oc/opencode/api/experimental/persistent-pty/pty_1/connect", "127.1.2.1", 8123
    )
    assert h["Origin"] == "http://127.1.2.1:8123" and h["Host"] == "127.1.2.1:8123"


def test_other_requests_keep_their_origin_and_host():
    h = headers()
    backend_origin(h, "/user/jo/oc/opencode/api/session", "127.1.2.1", 8123)
    assert h["Origin"] == "https://assistant.example" and h["Host"] == "hub.example"


def test_a_ticket_request_without_origin_is_left_alone():
    h = HTTPHeaders({"Host": "hub.example"})
    backend_origin(h, TOKEN, "127.1.2.1", 8123)
    assert "Origin" not in h and h["Host"] == "hub.example"


linux_only = pytest.mark.skipif(not os.path.exists("/proc/net/tcp"), reason="Linux only")


@pytest.fixture
async def backend():
    """A listening server on loopback that records the Authorization header of
    every request it gets."""
    seen = []

    async def info(request):
        seen.append(request.headers.get("Authorization"))
        return web.json_response({"version": "2.5.1", "hostname": "node.example.org"})

    app = web.Application()
    app.router.add_get("/api/info", info)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    yield SimpleNamespace(port=port, seen=seen)
    await runner.cleanup()


def fake_handler(port):
    handler = SimpleNamespace(
        address="127.0.0.1",
        port=port,
        log=logging.getLogger("test"),
        get_request_headers_override=lambda: {"Authorization": "Basic secret"},
        assistant=SimpleNamespace(unverified_listener=False),
        state={"proc": SimpleNamespace(pid=4242)},
    )
    handler.listener_is_ours = lambda: OpenCodeProxyHandler.listener_is_ours(handler)
    return handler


def probe(port):
    return OpenCodeProxyHandler._http_ready_func(fake_handler(port), None)


@linux_only
def test_every_request_checks_the_listener():
    # simpervisor restarts a failed launcher with the same port and password
    # without the readiness check: a port another user took meanwhile is refused.
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    handler = fake_handler(port)
    try:
        with pytest.raises(HTTPError) as e:
            OpenCodeProxyHandler.check_listener(handler)
        assert e.value.status_code == 503
        s.listen()
        OpenCodeProxyHandler.check_listener(handler)
    finally:
        s.close()


@linux_only
def test_listener_uids_names_the_user_of_the_listening_socket():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen()
    try:
        assert listener_uids("127.0.0.1", s.getsockname()[1]) == {os.getuid()}
    finally:
        s.close()


@linux_only
def test_listener_uids_is_empty_when_nothing_listens():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    assert listener_uids("127.0.0.1", port) == set()


@linux_only
def test_listener_uids_ignores_a_listener_on_another_address():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen()
    try:
        assert listener_uids("127.7.7.7", s.getsockname()[1]) == set()
    finally:
        s.close()


@linux_only
async def test_the_password_goes_to_a_listener_of_this_user(backend):
    assert await probe(backend.port) is True
    assert backend.seen == ["Basic secret"]


@linux_only
async def test_the_password_is_not_sent_to_another_users_listener(backend, monkeypatch):
    other = os.getuid() + 1
    monkeypatch.setattr(opencode.os, "getuid", lambda: other)
    assert await probe(backend.port) is False
    assert backend.seen == []


@linux_only
async def test_the_password_is_not_sent_while_nothing_listens():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    assert await probe(port) is False


async def test_where_there_is_no_proc_net_tcp_the_check_is_skipped(monkeypatch):
    monkeypatch.setattr(opencode.sys, "platform", "darwin")
    assert listener_uids("127.0.0.1", 1) is None


@linux_only
async def test_the_password_is_not_sent_when_the_listener_cannot_be_told(backend, monkeypatch):
    def unreadable(address, port):
        raise PermissionError("/proc/net/tcp")

    monkeypatch.setattr(opencode, "listener_uids", unreadable)
    assert await probe(backend.port) is False
    assert backend.seen == []


async def test_a_system_that_cannot_tell_gets_no_password(backend, monkeypatch):
    monkeypatch.setattr(opencode, "listener_uids", lambda address, port: None)
    assert await probe(backend.port) is False
    assert backend.seen == []


async def test_unverified_listener_is_for_development_only(backend, monkeypatch):
    monkeypatch.setattr(opencode, "listener_uids", lambda address, port: None)
    handler = fake_handler(backend.port)
    handler.assistant.unverified_listener = True
    assert await OpenCodeProxyHandler._http_ready_func(handler, None) is True
    assert backend.seen == ["Basic secret"]
    # Only the version is kept, for the router's Server page, with the
    # launcher it came from.
    assert handler.state["opencode_version"] == (4242, "2.5.1")


async def test_a_reply_without_a_version_is_still_ready(monkeypatch):
    async def info(request):
        return web.json_response({"name": "a later opencode"})

    app = web.Application()
    app.router.add_get("/api/info", info)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    monkeypatch.setattr(opencode, "listener_uids", lambda address, port: None)
    handler = fake_handler(site._server.sockets[0].getsockname()[1])
    handler.assistant.unverified_listener = True
    try:
        assert await OpenCodeProxyHandler._http_ready_func(handler, None) is True
    finally:
        await runner.cleanup()
    assert handler.state["opencode_version"] == (4242, None)


async def test_a_stopped_sandbox_forgets_its_opencode_version():
    state = {"opencode_version": (4242, "2.5.1"), "may_start": True}
    await opencode.stop_in(state)
    assert "opencode_version" not in state


def test_the_proxy_is_shown_without_its_password(monkeypatch):
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.setenv("https_proxy", "http://user:pa55word@proxy.example.org:3128/")
    assert proxy_shown() == "http://proxy.example.org:3128"
    monkeypatch.setenv("https_proxy", "proxy.example.org:3128")
    assert proxy_shown() == "http://proxy.example.org:3128"
    monkeypatch.delenv("https_proxy")
    assert proxy_shown() == ""


def test_a_profile_directory_replaced_by_a_symlink_is_refused(tmp_path):
    real = tmp_path / "project"
    real.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    cmd = ["true"]
    with mock.patch("os.execvp") as execvp:
        launch.main([str(real), *cmd])
        assert execvp.called
        execvp.reset_mock()
        # The site's default is checked the same way as a profile's directory.
        real.rmdir()
        real.symlink_to(other)
        assert launch.main([str(real), *cmd]) == 1
        assert not execvp.called


def test_a_token_in_the_url_does_not_reach_opencode():
    handler = object.__new__(OpenCodeProxyHandler)
    handler.request = SimpleNamespace(query="a=1&token=hubtoken&b=x%3Fy")
    with mock.patch.object(
        opencode.ProxyHandler,
        "get_client_uri",
        lambda self, *a: "http://127.1.2.1:4096/opencode/x?" + self.request.query,
    ):
        uri = handler.get_client_uri("http", "127.1.2.1", 4096, "/x")
    assert uri == "http://127.1.2.1:4096/opencode/x?a=1&b=x%3Fy"


def test_opencode_cannot_set_a_cookie_on_the_hub_host():
    handler = object.__new__(OpenCodeProxyHandler)
    seen = []
    with (
        mock.patch.object(
            opencode.SuperviseAndProxyHandler, "set_header", lambda s, k, v: seen.append(k)
        ),
        mock.patch.object(
            opencode.SuperviseAndProxyHandler, "add_header", lambda s, k, v: seen.append(k)
        ),
    ):
        handler.set_header("Set-Cookie", "jupyterhub-session-id=evil; Path=/")
        handler.add_header("set-cookie", "x=1")
        handler.set_header("Content-Type", "text/html")
    assert seen == ["Content-Type"]


@pytest.mark.parametrize(
    ("token", "headers", "status"),
    [(False, {}, 403), (True, {"Service-Worker": "script"}, 403), (True, {}, None)],
)
async def test_opencode_is_reached_with_a_token_only(token, headers, status):
    handler = object.__new__(OpenCodeProxyHandler)
    handler.request = SimpleNamespace(headers=headers)

    async def parent_prepare(self, *a, **k):
        if token:
            self._token_authenticated = True

    with mock.patch.object(opencode.SuperviseAndProxyHandler, "prepare", parent_prepare):
        if status is None:
            await handler.prepare()
        else:
            with pytest.raises(HTTPError) as e:
                await handler.prepare()
            assert e.value.status_code == status


def test_the_launcher_gets_none_of_the_jupyter_servers_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("JUPYTERHUB_API_TOKEN", "hub-secret")
    monkeypatch.setenv("JPY_API_TOKEN", "jpy-secret")
    monkeypatch.setenv("BWOPENCODE2_SERVE_PASSWORD", "kept")
    seen = {}
    with mock.patch("os.execvp", lambda *a: seen.update(os.environ)):
        launch.main([str(tmp_path), "true"])
    assert "JUPYTERHUB_API_TOKEN" not in seen and "JPY_API_TOKEN" not in seen
    assert seen["BWOPENCODE2_SERVE_PASSWORD"] == "kept"


@pytest.mark.parametrize(
    ("required", "signed_in", "starts"),
    [(True, False, False), (True, True, True), (False, False, True)],
)
async def test_the_sandbox_starts_only_after_a_required_sign_in(
    monkeypatch, required, signed_in, starts
):
    started = []

    async def parent(self):
        started.append(True)

    async def status(op, **fields):
        return {"signed_in": signed_in}

    monkeypatch.setattr(opencode.SuperviseAndProxyHandler, "ensure_process", parent)
    handler = object.__new__(OpenCodeProxyHandler)
    handler.state = {"proc_lock": asyncio.Lock()}
    handler.assistant = SimpleNamespace(
        holder=SimpleNamespace(call=status), require_signin=required, opencode_port=24800
    )
    if starts:
        await OpenCodeProxyHandler.ensure_process(handler)
    else:
        with pytest.raises(HTTPError) as e:
            await OpenCodeProxyHandler.ensure_process(handler)
        assert e.value.status_code == 403
    assert started == ([True] if starts else [])


def test_a_range_taken_by_others_still_gives_a_port():
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        held = taken.getsockname()[1]
        port = opencode.free_port("127.0.0.1", f"{held}-{held}")
        assert port != held
        with socket.socket() as s:
            s.bind(("127.0.0.1", port))


async def test_a_restart_after_a_clean_exit_is_checked_too(monkeypatch):
    started = []

    async def parent(self):
        started.append(True)

    async def status(op, **fields):
        return {"signed_in": False}

    monkeypatch.setattr(opencode.SuperviseAndProxyHandler, "ensure_process", parent)
    handler = object.__new__(OpenCodeProxyHandler)
    dead = SimpleNamespace(running=False, returncode=0)
    handler.state = {"proc_lock": asyncio.Lock(), "proc": dead, "password": "p"}
    handler.assistant = SimpleNamespace(
        holder=SimpleNamespace(call=status), require_signin=True, opencode_port=24800
    )
    with pytest.raises(HTTPError) as e:
        await OpenCodeProxyHandler.ensure_process(handler)
    assert e.value.status_code == 403 and started == []


async def test_stop_in_ends_the_sandbox():
    killed = []

    async def kill():
        killed.append(True)

    state = {"proc": SimpleNamespace(kill=kill)}
    await opencode.stop_in(state)
    assert killed == [True] and "proc" not in state


async def test_no_start_without_the_check_since_the_last_stop():
    handler = object.__new__(OpenCodeProxyHandler)
    handler.state = {"may_start": True}
    await opencode.stop_in(handler.state)
    with pytest.raises(HTTPError) as e:
        OpenCodeProxyHandler.get_cmd(handler)
    assert e.value.status_code == 503


def cmd_handler(versions_dir=""):
    handler = object.__new__(OpenCodeProxyHandler)
    handler.state = {"may_start": True, "port": 4000}
    handler.assistant = SimpleNamespace(
        opencode_profile=None,
        opencode_cwd="/p",
        launcher=["bwopencode2"],
        opencode_versions_dir=versions_dir,
    )
    return handler


def env_handler(redirect_uri):
    handler = object.__new__(OpenCodeProxyHandler)
    handler.state = {"password": "pw", "port": 4000}
    handler.assistant = SimpleNamespace(creds_dir="", redirect_uri=redirect_uri)
    return handler


def test_the_sandbox_is_told_the_routers_address():
    env = OpenCodeProxyHandler.get_env(
        env_handler("https://assistant.example.org/_assistant/signin/callback")
    )
    assert env["N2SN_ROUTER_URL"] == "https://assistant.example.org"


def test_no_router_address_without_a_redirect_uri():
    assert "N2SN_ROUTER_URL" not in OpenCodeProxyHandler.get_env(env_handler(""))


def test_the_launcher_starts_python_isolated(tmp_path, monkeypatch):
    # Python finds the module before launch removes the Hub credentials: only
    # in the installed packages, not in the working directory.
    monkeypatch.setenv("HOME", str(tmp_path))
    cmd = OpenCodeProxyHandler.get_cmd(cmd_handler())
    assert cmd[1:4] == ["-I", "-m", "n2snassistant.server.launch"]


def test_the_chosen_opencode_version_is_read_at_every_start(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HOME", str(tmp_path))
    builds = tmp_path / "opt" / "opencode2"
    exe = builds / "2.6.0" / settings.OPENCODE_EXE
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    (tmp_path / ".config").mkdir()
    file = tmp_path / ".config" / "n2snassistant.json"
    handler = cmd_handler(str(builds))

    cmd = OpenCodeProxyHandler.get_cmd(handler)
    assert "--opencode2-dir" not in cmd and handler.state["opencode_choice"] == ""

    file.write_text('{"opencode": "2.6.0"}')
    cmd = OpenCodeProxyHandler.get_cmd(handler)
    assert cmd[-2:] == ["--opencode2-dir", str(builds / "2.6.0")]
    assert handler.state["opencode_choice"] == "2.6.0"

    file.write_text('{"opencode": "../2.6.0"}')
    cmd = OpenCodeProxyHandler.get_cmd(handler)
    assert "--opencode2-dir" not in cmd and handler.state["opencode_choice"] == ""
    assert "opencode is not a version name" in caplog.text


def test_no_version_is_passed_when_the_site_offers_none(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".config").mkdir()
    (tmp_path / ".config" / "n2snassistant.json").write_text('{"opencode": "2.6.0"}')
    handler = cmd_handler()
    assert "--opencode2-dir" not in OpenCodeProxyHandler.get_cmd(handler)


async def test_a_stopped_sandbox_forgets_its_opencode_choice():
    state = {"opencode_choice": "2.6.0"}
    await opencode.stop_in(state)
    assert "opencode_choice" not in state


async def test_a_dead_handle_is_killed_before_it_is_dropped(monkeypatch):
    killed = []

    async def parent(self):
        pass

    async def kill():
        killed.append(True)

    async def status(op, **fields):
        return {"signed_in": True}

    monkeypatch.setattr(opencode.SuperviseAndProxyHandler, "ensure_process", parent)
    handler = object.__new__(OpenCodeProxyHandler)
    dead = SimpleNamespace(running=False, returncode=1, kill=kill)
    handler.state = {"proc_lock": asyncio.Lock(), "proc": dead, "password": "p"}
    handler.assistant = SimpleNamespace(
        holder=SimpleNamespace(call=status), require_signin=True, opencode_port=24800
    )
    quiet = SimpleNamespace(warning=lambda *a: None)
    monkeypatch.setattr(OpenCodeProxyHandler, "log", property(lambda self: quiet))
    await OpenCodeProxyHandler.ensure_process(handler)
    assert killed == [True] and "proc" not in handler.state and handler.state["may_start"]
