"""Which versions are deployed: the router's health check and the server's
status name them; the Server page shows them (tests/test_server_page.py)."""

import json
from importlib.metadata import version
from types import SimpleNamespace

from n2snassistant import __version__
from n2snassistant.router.handlers import Health
from n2snassistant.server.auth import StatusHandler


def test_the_version_is_the_installed_packages():
    assert __version__ == version("n2snassistant")


def test_the_health_check_names_the_routers_version():
    out = []
    handler = object.__new__(Health)
    handler.set_header = lambda name, value: None
    handler.finish = out.append
    Health.get(handler)
    assert json.loads(out[0]) == {"status": "ok", "version": __version__}


def status_of(tmp_path, monkeypatch, state):
    monkeypatch.setenv("HOME", str(tmp_path))
    out = []

    class NoHolder(StatusHandler):
        holder = None

    handler = object.__new__(NoHolder)
    handler.opencode_state = state
    handler.assistant = SimpleNamespace(
        require_signin=False,
        opencode_profile=None,
        opencode_cwd=str(tmp_path),
        site_cwd=str(tmp_path),
        cwd_note="",
        opencode_versions_dir="",
    )
    handler.finish = out.append
    return handler, out


async def test_the_status_names_the_servers_and_opencodes_versions(tmp_path, monkeypatch):
    state = {"proc": SimpleNamespace(pid=42), "opencode_version": (42, "2.5.1")}
    handler, out = status_of(tmp_path, monkeypatch, state)
    await StatusHandler.get.__wrapped__(handler)
    reply = json.loads(out[0])
    assert reply["version"] == __version__
    assert reply["opencode"]["version"] == "2.5.1"


async def test_a_launcher_restarted_without_the_check_has_no_known_version(tmp_path, monkeypatch):
    # simpervisor restarted the launcher (a new pid); its OpenCode was not asked.
    state = {"proc": SimpleNamespace(pid=43), "opencode_version": (42, "2.5.1")}
    handler, out = status_of(tmp_path, monkeypatch, state)
    await StatusHandler.get.__wrapped__(handler)
    assert json.loads(out[0])["opencode"]["version"] is None


async def test_the_status_names_the_opencode_choice_in_use_and_for_the_next_start(
    tmp_path, monkeypatch
):
    state = {"proc": SimpleNamespace(pid=42), "opencode_choice": "2.6.0"}
    handler, out = status_of(tmp_path, monkeypatch, state)
    (tmp_path / ".config").mkdir()
    (tmp_path / ".config" / "n2snassistant.json").write_text('{"opencode": "2.7.0"}')
    await StatusHandler.get.__wrapped__(handler)
    reply = json.loads(out[0])["opencode"]
    assert reply["choice"] == "2.6.0"
    assert reply["next_choice"] == ""
    assert reply["next_note"] == "this server offers no other OpenCode versions"


async def test_no_choice_is_in_use_without_a_sandbox(tmp_path, monkeypatch):
    handler, out = status_of(tmp_path, monkeypatch, {"opencode_choice": "2.6.0"})
    await StatusHandler.get.__wrapped__(handler)
    reply = json.loads(out[0])["opencode"]
    assert reply["choice"] is None and reply["next_choice"] == "" and reply["next_note"] == ""


async def test_no_choice_is_in_use_once_the_launcher_has_exited(tmp_path, monkeypatch):
    # The handle stays in the state until the next request to OpenCode.
    state = {"proc": SimpleNamespace(pid=42, running=False), "opencode_choice": "2.6.0"}
    handler, out = status_of(tmp_path, monkeypatch, state)
    await StatusHandler.get.__wrapped__(handler)
    reply = json.loads(out[0])["opencode"]
    assert reply["running"] is False and reply["choice"] is None
