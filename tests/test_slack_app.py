"""The router's Slack client against dev/fake_slack.py (a real HTTP server on a free port)."""

import base64
import hashlib
import importlib.util
import pathlib

import pytest
from tornado.httpserver import HTTPServer
from tornado.testing import bind_unused_port

from n2snassistant.router.connections import ProviderError
from n2snassistant.router.slack import SlackApp

DEV = pathlib.Path(__file__).resolve().parent.parent / "dev"
REDIRECT = "https://assistant.example/_assistant/slack/callback"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, DEV / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
async def fake():
    mod = _load("fake_slack")
    sock, port = bind_unused_port()
    server = HTTPServer(mod.make_app())
    server.add_sockets([sock])
    mod.base = f"http://127.0.0.1:{port}"
    yield mod
    server.stop()
    await server.close_all_connections()


def _app(fake, secret=""):
    return SlackApp(
        fake.CLIENT_ID,
        secret,
        fake.ENTERPRISE_ID,
        REDIRECT,
        url=fake.base,
        api_url=fake.base + "/api",
    )


def _code(fake, verifier="the-verifier"):
    """What the browser would bring back from Slack's authorize page."""
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    code = f"code-{len(fake.CODES)}"
    fake.CODES[code] = {
        "challenge": challenge.rstrip(b"=").decode(),
        "redirect_uri": REDIRECT,
        "scope": "channels:read",
    }
    return code, verifier


async def test_exchange_returns_expiring_org_tokens_and_the_identity(fake):
    code, verifier = _code(fake)
    out = await _app(fake).exchange(code, verifier)
    assert out["access_token"] in fake.ACCESS
    assert out["refresh_token"].startswith("xoxe-") and out["expires_in"] == 1200
    assert out["login"] == "fake.user in fake-org"
    assert fake.STATE["exchanges"] == 1


async def test_exchange_with_a_wrong_verifier_is_refused(fake):
    code, _ = _code(fake)
    with pytest.raises(ProviderError) as e:
        await _app(fake).exchange(code, "another-verifier")
    assert e.value.error == "bad_code_verifier"


async def test_a_single_workspace_token_is_refused_and_revoked_with_a_clear_reason(fake):
    fake.reset(org=False)
    code, verifier = _code(fake)
    with pytest.raises(ProviderError) as e:
        await _app(fake).exchange(code, verifier)
    assert e.value.error == "wrong_organization"
    assert "workspace TFAKE" in e.value.description
    assert len(fake.STATE["revoked"]) == 1 and not fake.ACCESS


async def test_a_token_for_another_organization_is_refused_and_revoked(fake):
    fake.reset(enterprise="EOTHER")
    code, verifier = _code(fake)
    with pytest.raises(ProviderError) as e:
        await _app(fake).exchange(code, verifier)
    assert e.value.error == "wrong_organization"
    assert "organization EOTHER" in e.value.description
    assert len(fake.STATE["revoked"]) == 1 and not fake.ACCESS


async def test_a_token_without_rotation_is_refused_and_revoked(fake):
    fake.reset(rotation=False)
    code, verifier = _code(fake)
    with pytest.raises(ProviderError) as e:
        await _app(fake).exchange(code, verifier)
    assert e.value.error == "no_refresh_token"
    assert len(fake.STATE["revoked"]) == 1 and not fake.ACCESS


async def test_a_missing_client_secret_is_named(fake):
    fake.reset(need_secret=True)
    code, verifier = _code(fake)
    with pytest.raises(ProviderError) as e:
        await _app(fake).exchange(code, verifier)
    assert e.value.error == "client_secret_needed"
    assert "N2SNASSISTANT_SLACK_CLIENT_SECRET" in e.value.description


async def test_the_client_secret_is_sent_as_basic_auth_when_there_is_one(fake):
    fake.reset(need_secret=True)
    code, verifier = _code(fake)
    out = await _app(fake, secret=fake.SECRET).exchange(code, verifier)
    assert out["login"] == "fake.user in fake-org"


async def test_a_refresh_token_works_once(fake):
    app = _app(fake)
    code, verifier = _code(fake)
    first = await app.exchange(code, verifier)
    second = await app.refresh(first["refresh_token"])
    assert second["refresh_token"] != first["refresh_token"] and second["expires_in"] == 43200
    assert fake.STATE["refreshes"] == 1
    with pytest.raises(ProviderError) as e:
        await app.refresh(first["refresh_token"])
    assert e.value.error == "invalid_refresh_token"


@pytest.mark.parametrize(
    "install", [{"org": False}, {"enterprise": "EOTHER"}], ids=["workspace", "other-org"]
)
async def test_a_refresh_for_another_install_is_refused_and_revoked(fake, install):
    app = _app(fake)
    code, verifier = _code(fake)
    first = await app.exchange(code, verifier)
    fake.CONFIG.update(install)
    with pytest.raises(ProviderError) as e:
        await app.refresh(first["refresh_token"])
    assert e.value.error == "wrong_organization"
    assert len(fake.STATE["revoked"]) == 1


async def test_a_brief_auth_test_failure_is_tried_once_more(fake):
    app = _app(fake)
    code, verifier = _code(fake)
    first = await app.exchange(code, verifier)
    fake.CONFIG["auth_test_busy"] = 1
    second = await app.refresh(first["refresh_token"])
    assert second["access_token"] and not fake.STATE["revoked"]


async def test_a_token_that_cannot_be_checked_is_not_revoked(fake):
    app = _app(fake)
    code, verifier = _code(fake)
    first = await app.exchange(code, verifier)
    fake.CONFIG["auth_test_busy"] = 2
    with pytest.raises(ProviderError) as e:
        await app.refresh(first["refresh_token"])
    assert e.value.error == "service_unavailable" and not fake.STATE["revoked"]


async def test_an_empty_auth_test_answer_is_tried_again_and_never_revokes(fake):
    app = _app(fake)
    code, verifier = _code(fake)
    first = await app.exchange(code, verifier)
    fake.CONFIG["auth_test_empty"] = 1
    second = await app.refresh(first["refresh_token"])
    assert second["access_token"] and not fake.STATE["revoked"]
    fake.CONFIG["auth_test_empty"] = 2
    with pytest.raises(ProviderError) as e:
        await app.refresh(second["refresh_token"])
    assert e.value.error == "bad_answer" and not fake.STATE["revoked"]


async def test_a_refresh_whose_answer_is_lost_is_not_repeated(fake):
    app = _app(fake)
    code, verifier = _code(fake)
    first = await app.exchange(code, verifier)
    fake.CONFIG["drop_refresh"] = True
    with pytest.raises(ProviderError) as e:
        await app.refresh(first["refresh_token"])
    assert e.value.error == "unreachable"
    assert fake.STATE["refresh_requests"] == 1


async def test_a_malformed_refresh_token_never_reaches_slack(fake):
    with pytest.raises(ProviderError) as e:
        await _app(fake).refresh("not-a-slack-token")
    assert e.value.error == "invalid_refresh_token" and fake.STATE["refresh_requests"] == 0


async def test_revoke_and_a_token_that_is_already_gone(fake):
    app = _app(fake)
    code, verifier = _code(fake)
    out = await app.exchange(code, verifier)
    await app.revoke(out["access_token"])
    assert fake.STATE["revoked"] == [out["access_token"]]
    await app.revoke(out["access_token"])  # Slack says invalid_auth: as good as revoked
