"""The Microsoft 365 connection: a direct Entra public client, no router, and a token is kept only
if it is what was agreed (tenant, Graph, client, delegated read scopes, the Hub user)."""

import base64
import json
import urllib.parse

import pytest

from n2snassistant.server.holder import EntraError, Holder

CLIENT = "m365-client"
SCOPE = "User.Read Mail.Read Calendars.Read Calendars.Read.Shared"
AUTHORITY = "https://login.example/tenant"


def _jwt(claims: dict) -> str:
    def b64(d):
        return base64.urlsafe_b64encode(d).rstrip(b"=").decode()

    return ".".join((b64(b'{"alg":"none"}'), b64(json.dumps(claims).encode()), b64(b"sig")))


class FakeEntra:
    """The sign-in client's token endpoint is not used here."""

    def __init__(self, authority, client_id):
        self.authority, self.client_id = authority, client_id

    authorize_endpoint = AUTHORITY + "/oauth2/v2.0/authorize"


class FakeGraph:
    """The token endpoint for the Microsoft 365 client; `over` changes claims of the token."""

    instances = []

    def __init__(self, authority, client_id):
        self.authority, self.client_id = authority, client_id
        self.redeemed, self.refreshed = [], []
        self.user = "jdoe@example.org"
        self.over = {}
        self.fail_refresh_with = None
        self.n = 0
        FakeGraph.instances.append(self)

    @property
    def authorize_endpoint(self):
        return self.authority + "/oauth2/v2.0/authorize"

    def _access(self):
        self.n += 1
        claims = {
            "tid": "tenant",
            "aud": "https://graph.microsoft.com",
            "appid": CLIENT,
            "oid": "oid-1",
            "upn": self.user,
            "scp": SCOPE + " openid profile email",
            "n": self.n,
        }
        claims.update(self.over)
        return _jwt({k: v for k, v in claims.items() if v is not None})

    def redeem_code(self, code, verifier, redirect_uri, scope):
        self.redeemed.append((code, verifier, redirect_uri, scope))
        if code != "good-code":
            raise EntraError("invalid_grant", "bad code")
        return {
            "access_token": self._access(),
            "refresh_token": "rt-1",
            "id_token": _jwt(
                {"preferred_username": self.user, "name": "J Doe", "oid": "oid-1", "tid": "tenant"}
            ),
            "expires_in": 3600,
        }

    def refresh(self, refresh_token, scope):
        self.refreshed.append((refresh_token, scope))
        if self.fail_refresh_with:
            raise EntraError(self.fail_refresh_with, "refresh failed")
        return {
            "access_token": self._access(),
            "refresh_token": f"rt-{len(self.refreshed) + 1}",
            "expires_in": 3600,
        }


class NoBroker:
    def __init__(self, *args):
        pass

    def __getattr__(self, name):
        raise AssertionError(f"a direct connection must not call the router ({name})")


def factory(authority, client_id):
    cls = FakeGraph if client_id == CLIENT else FakeEntra
    return cls(authority, client_id)


@pytest.fixture
def clock():
    class Clock:
        t = 1_000_000.0

        def __call__(self):
            return self.t

    return Clock()


@pytest.fixture
def h(tmp_path, clock):
    FakeGraph.instances = []
    holder = Holder(entra_factory=factory, now=clock, broker_factory=NoBroker)
    reply = holder.handle(
        {
            "op": "configure",
            "client_id": "client-1",
            "authority": AUTHORITY,
            "scopes": {"aifapim": "api://gw/access_as_user"},
            "redirect_uri": "https://assistant.example/_assistant/callback",
            "creds_dir": str(tmp_path / "creds"),
            "min_ttl": 1800,
            "refresh_interval": 900,
            "user_domains": ["example.org"],
            "connections": {
                "broker_url": "https://assistant.example/_assistant",
                "hub_token": "hub-token",
                "providers": {
                    "m365": {
                        "kind": "entra",
                        "client_id": CLIENT,
                        "redirect_uri": "https://assistant.example/_assistant/m365/callback",
                        "scope": SCOPE,
                    }
                },
            },
        }
    )
    assert reply == {"ok": True}
    return holder


def graph() -> FakeGraph:
    return FakeGraph.instances[0]


def connect(h, user="jdoe", code="good-code"):
    begin = h.handle({"op": "connect_begin", "provider": "m365", "expected_user": user})
    return begin, h.handle(
        {"op": "connect_finish", "provider": "m365", "code": code, "state": begin["state"]}
    )


def token_file(tmp_path):
    return (tmp_path / "creds" / "m365" / "token").read_text()


def test_begin_is_a_pkce_authorize_url_at_entra(h):
    begin = h.handle({"op": "connect_begin", "provider": "m365", "expected_user": "jdoe"})
    url = urllib.parse.urlparse(begin["authorize_url"])
    q = urllib.parse.parse_qs(url.query)
    assert url.geturl().startswith(AUTHORITY + "/oauth2/v2.0/authorize?")
    assert q["client_id"] == [CLIENT]
    assert q["response_type"] == ["code"] and q["code_challenge_method"] == ["S256"]
    assert q["redirect_uri"] == ["https://assistant.example/_assistant/m365/callback"]
    assert q["scope"] == [f"openid profile offline_access {SCOPE}"]
    assert "client_secret" not in q


def test_connect_keeps_the_token_without_calling_the_router(h, tmp_path):
    begin, reply = connect(h)
    assert reply == {"ok": True, "login": "jdoe@example.org"}
    assert token_file(tmp_path).count(".") == 2
    code, verifier, redirect, scope = graph().redeemed[0]
    assert verifier and redirect.endswith("/m365/callback")
    assert scope == f"openid profile offline_access {SCOPE}"
    status = h.handle({"op": "status"})["connections"]["m365"]
    assert status["connected"] is True and status["login"] == "jdoe@example.org"
    assert (tmp_path / "creds" / "aifapim" / "token").read_text() == ""


@pytest.mark.parametrize(
    ("user", "expected", "error"),
    [
        ("jroe@example.org", "jdoe", "wrong_account"),
        ("jdoe@example.org", "", "wrong_account"),
        ("jdoe@other.example", "jdoe", "wrong_account"),
    ],
)
def test_a_token_for_someone_else_is_never_kept(h, tmp_path, user, expected, error):
    begin = h.handle({"op": "connect_begin", "provider": "m365", "expected_user": expected})
    graph().user = user
    reply = h.handle(
        {"op": "connect_finish", "provider": "m365", "code": "good-code", "state": begin["state"]}
    )
    assert reply["ok"] is False and reply["error"] == error
    assert token_file(tmp_path) == ""
    assert h.handle({"op": "status"})["connections"]["m365"]["connected"] is False


@pytest.mark.parametrize(
    "over",
    [
        {"tid": "another-tenant"},
        {"aud": "api://gw"},
        {"appid": "another-client"},
        {"roles": ["Mail.Read"]},
        {"idtyp": "app"},
        {"scp": SCOPE + " Mail.ReadWrite"},
        {"scp": SCOPE + " Mail.Send openid"},
        {"scp": None},
        {"oid": "another-oid"},
    ],
)
def test_a_token_that_is_not_what_was_agreed_is_never_kept(h, tmp_path, over):
    begin = h.handle({"op": "connect_begin", "provider": "m365", "expected_user": "jdoe"})
    graph().over = over
    reply = h.handle(
        {"op": "connect_finish", "provider": "m365", "code": "good-code", "state": begin["state"]}
    )
    assert reply["ok"] is False and reply["error"] == "unexpected_token", reply
    assert token_file(tmp_path) == ""
    assert h.handle({"op": "status"})["connections"]["m365"]["connected"] is False


def test_a_token_with_a_fewer_scopes_is_fine(h, tmp_path):
    begin = h.handle({"op": "connect_begin", "provider": "m365", "expected_user": "jdoe"})
    graph().over = {"scp": "Mail.Read User.Read openid profile"}
    reply = h.handle(
        {"op": "connect_finish", "provider": "m365", "code": "good-code", "state": begin["state"]}
    )
    assert reply["ok"] is True


def test_a_bad_code_leaves_nothing_connected(h, tmp_path):
    _, reply = connect(h, code="bad-code")
    assert reply["ok"] is False and reply["error"] == "invalid_grant"
    assert token_file(tmp_path) == ""
    assert h.handle({"op": "status"})["connections"]["m365"]["error"]["error"] == "invalid_grant"


def test_the_state_is_single_use_and_checked(h):
    begin, _ = connect(h)
    again = h.handle(
        {"op": "connect_finish", "provider": "m365", "code": "good-code", "state": begin["state"]}
    )
    assert again == {"ok": False, "error": "unknown_state"}


def test_renew_replaces_the_token_and_the_refresh_token(h, tmp_path):
    connect(h)
    first = token_file(tmp_path)
    assert h.handle({"op": "connect_refresh", "provider": "m365"})["ok"] is True
    assert graph().refreshed == [("rt-1", SCOPE + " offline_access")]
    assert token_file(tmp_path) != first
    h.handle({"op": "connect_refresh", "provider": "m365"})
    assert graph().refreshed[1][0] == "rt-2"


def test_the_periodic_refresh_renews_before_the_token_expires(h, tmp_path, clock):
    connect(h)
    first = token_file(tmp_path)
    h.tick()
    assert graph().refreshed == []  # an hour left, min_ttl is 30 minutes
    clock.t += 45 * 60
    h.tick()
    assert len(graph().refreshed) == 1 and token_file(tmp_path) != first


def test_a_refresh_for_another_person_or_scope_disconnects(h, tmp_path):
    connect(h)
    graph().over = {"oid": "another-oid"}
    reply = h.handle({"op": "connect_refresh", "provider": "m365"})
    assert reply["ok"] is False and reply["error"] == "unexpected_token"
    assert token_file(tmp_path) == ""
    assert h.handle({"op": "status"})["connections"]["m365"]["connected"] is False


def test_a_dead_refresh_token_disconnects(h, tmp_path):
    connect(h)
    graph().fail_refresh_with = "invalid_grant"
    reply = h.handle({"op": "connect_refresh", "provider": "m365"})
    assert reply["error"] == "invalid_grant" and token_file(tmp_path) == ""


def test_a_failed_refresh_for_another_reason_keeps_the_connection(h, tmp_path):
    connect(h)
    token = token_file(tmp_path)
    graph().fail_refresh_with = "request_failed"
    reply = h.handle({"op": "connect_refresh", "provider": "m365"})
    assert reply["error"] == "request_failed"
    assert token_file(tmp_path) == token
    assert h.handle({"op": "status"})["connections"]["m365"]["connected"] is True


def test_disconnect_and_sign_out_empty_the_file_and_never_call_the_router(h, tmp_path):
    connect(h)
    assert h.handle({"op": "connect_logout", "provider": "m365"}) == {"ok": True}
    assert token_file(tmp_path) == ""
    connect(h)
    assert h.handle({"op": "logout"}) == {"ok": True}
    assert token_file(tmp_path) == ""
    assert h.handle({"op": "connect_refresh", "provider": "m365"})["error"] == "not_connected"


def test_a_failed_first_write_keeps_who_signed_in(h, tmp_path, clock):
    def broken(*_):
        raise OSError("no space left on device")

    write = h.store.write
    h.store.write = broken
    assert connect(h)[1]["ok"] is False
    h.store.write = write
    h.tick()
    assert h.handle({"op": "status"})["connections"]["m365"]["connected"] is True
    assert token_file(tmp_path) != ""
