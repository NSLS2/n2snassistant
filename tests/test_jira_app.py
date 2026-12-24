"""The router's Jira client against dev/fake_jira.py (a real HTTP server on a free port)."""

import base64
import hashlib
import importlib.util
import pathlib

import pytest
from tornado.httpserver import HTTPServer
from tornado.testing import bind_unused_port

from n2snassistant.router.connection_handlers import ConnectionsPage
from n2snassistant.router.connections import ProviderError
from n2snassistant.router.jira import JiraApp

DEV = pathlib.Path(__file__).resolve().parent.parent / "dev"
REDIRECT = "https://assistant.example/_assistant/jira/callback"


@pytest.fixture
async def fake():
    spec = importlib.util.spec_from_file_location("fake_jira", DEV / "fake_jira.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sock, port = bind_unused_port()
    server = HTTPServer(mod.make_app())
    server.add_sockets([sock])
    mod.base = f"http://127.0.0.1:{port}"
    yield mod
    server.stop()
    await server.close_all_connections()


def _app(fake, secret=None):
    return JiraApp(
        fake.CLIENT_ID,
        fake.SECRET if secret is None else secret,
        REDIRECT,
        auth_url=fake.base,
        api_url=fake.base,
    )


def _code(fake, challenge=""):
    code = f"code-{len(fake.CODES)}"
    fake.CODES[code] = {"redirect_uri": REDIRECT, "challenge": challenge}
    return code


async def test_exchange_returns_expiring_tokens_and_the_login(fake):
    out = await _app(fake).exchange(_code(fake), "ignored-verifier")
    assert out["access_token"] in fake.ACCESS
    assert out["refresh_token"] in fake.REFRESH and out["expires_in"] == 3600
    assert out["login"] == fake.EMAIL
    assert fake.STATE["exchanges"] == 1


async def test_a_wrong_client_secret_is_refused(fake):
    with pytest.raises(ProviderError) as e:
        await _app(fake, secret="wrong").exchange(_code(fake), "v")
    assert e.value.error == "http_401"


async def test_a_code_is_used_once(fake):
    code = _code(fake)
    await _app(fake).exchange(code, "v")
    with pytest.raises(ProviderError):
        await _app(fake).exchange(code, "v")


async def test_refresh_replaces_the_refresh_token(fake):
    app = _app(fake)
    first = await app.exchange(_code(fake), "v")
    second = await app.refresh(first["refresh_token"])
    assert second["refresh_token"] != first["refresh_token"]
    assert first["refresh_token"] not in fake.REFRESH
    assert fake.STATE["refreshes"] == 1


async def test_a_used_refresh_token_is_dead(fake):
    app = _app(fake)
    first = await app.exchange(_code(fake), "v")
    await app.refresh(first["refresh_token"])
    with pytest.raises(ProviderError) as e:
        await app.refresh(first["refresh_token"])
    assert e.value.error == "invalid_refresh_token"


async def test_an_answer_without_a_refresh_token_is_refused(fake):
    fake.reset(offline_access=False)
    with pytest.raises(ProviderError) as e:
        await _app(fake).exchange(_code(fake), "v")
    assert e.value.error == "no_refresh_token"


async def test_revoke_only_forgets(fake):
    out = await _app(fake).exchange(_code(fake), "v")
    assert await _app(fake).revoke(out["access_token"]) is None
    assert out["access_token"] in fake.ACCESS


async def test_a_wrong_client_secret_on_refresh_keeps_the_connection(fake):
    first = await _app(fake).exchange(_code(fake), "v")
    with pytest.raises(ProviderError) as e:
        await _app(fake, secret="wrong").refresh(first["refresh_token"])
    assert e.value.error == "http_401"
    assert first["refresh_token"] in fake.REFRESH


async def test_the_page_says_that_jira_can_change_data_connected_or_not(fake):
    for state in ({}, {"connected": True, "login": "jdoe@example.org"}):
        assert "read and write access to Jira" in ConnectionsPage.section(_app(fake), state)


async def test_the_login_comes_from_the_site_and_needs_no_profile_scope(fake):
    out = await _app(fake).exchange(_code(fake), "v")
    assert out["login"] == fake.EMAIL


async def test_a_token_that_reaches_no_site_is_refused(fake):
    fake.STATE["no_sites"] = True
    with pytest.raises(ProviderError) as e:
        await _app(fake).exchange(_code(fake), "v")
    assert e.value.error == "no_site"


def _challenge(verifier):
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


async def test_a_code_bound_to_a_challenge_is_redeemed_with_the_verifier(fake):
    code = _code(fake, challenge=_challenge("the-verifier"))
    out = await _app(fake).exchange(code, "the-verifier")
    assert out["access_token"] in fake.ACCESS


async def test_a_refusal_carries_atlassians_reason_for_the_page(fake):
    code = _code(fake, challenge=_challenge("the-verifier"))
    with pytest.raises(ProviderError) as e:
        await _app(fake).exchange(code, "another-verifier")
    assert e.value.error == "http_400"
    assert "invalid_request" in e.value.description
