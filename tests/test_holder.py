"""The token holder's state machine against a fake Entra token endpoint."""

import base64
import hashlib
import json
import os
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from n2snassistant.server.holder import BrokerError, EntraError, Holder, serve


def _jwt(claims: dict) -> str:
    def b64(d):
        return base64.urlsafe_b64encode(d).rstrip(b"=").decode()

    return ".".join((b64(b'{"alg":"none"}'), b64(json.dumps(claims).encode()), b64(b"sig")))


class FakeEntra:
    """Records calls; hands out tokens named after the scope."""

    def __init__(self, authority, client_id):
        self.authority = authority
        self.client_id = client_id
        self.redeemed = []
        self.refreshed = []
        self.user = "jdoe@example.org"
        self.fail_refresh_with = None
        # scope substring -> error: fail the refresh for that scope only
        self.fail_scope_with: dict[str, str] = {}
        # scope substring: refuse with AADSTS50105 (no role on that API)
        self.no_role_scopes: set[str] = set()
        self.rotate = True
        self.n = 0

    @property
    def authorize_endpoint(self):
        return self.authority + "/oauth2/v2.0/authorize"

    def _access(self, scope):
        self.n += 1
        return _jwt({"aud": scope.split("/")[2], "scp": "access_as_user", "n": self.n})

    def redeem_code(self, code, verifier, redirect_uri, scope):
        self.redeemed.append((code, verifier, redirect_uri, scope))
        if code != "good-code":
            raise EntraError("invalid_grant", "bad code")
        api_scope = [s for s in scope.split() if s.startswith("api://")][0]
        return {
            "access_token": self._access(api_scope),
            "refresh_token": "rt-1",
            "id_token": _jwt({"preferred_username": self.user, "name": "J Doe", "oid": "oid-1"}),
            "expires_in": 3600,
        }

    def refresh(self, refresh_token, scope):
        self.refreshed.append((refresh_token, scope))
        if self.fail_refresh_with:
            raise EntraError(self.fail_refresh_with, "refresh failed")
        for needle, error in self.fail_scope_with.items():
            if needle in scope:
                raise EntraError(error, f"refused for {needle}")
        for needle in self.no_role_scopes:
            if needle in scope:
                raise EntraError(
                    "invalid_grant", "AADSTS50105: the user is not assigned to a role", [50105]
                )
        api_scope = [s for s in scope.split() if s.startswith("api://")][0]
        out = {"access_token": self._access(api_scope), "expires_in": 3600}
        if self.rotate:
            out["refresh_token"] = f"rt-{len(self.refreshed) + 1}"
        return out


@pytest.fixture
def clock():
    class Clock:
        t = 1_000_000.0

        def __call__(self):
            return self.t

    return Clock()


@pytest.fixture
def holder(tmp_path, clock):
    h = Holder(entra_factory=FakeEntra, now=clock)
    reply = h.handle(
        {
            "op": "configure",
            "client_id": "client-1",
            "authority": "https://login.example/tenant",
            "scopes": {
                "aifapim": "api://gw/access_as_user",
                "observability": "api://obs/access_as_user",
            },
            "signin_api": "aifapim",
            "redirect_uri": "https://assistant.example/_assistant/callback",
            "creds_dir": str(tmp_path / "creds"),
            "min_ttl": 1800,
            "refresh_interval": 900,
            "user_domains": ["example.org"],
        }
    )
    assert reply == {"ok": True}
    return h


def test_requires_configure():
    h = Holder(entra_factory=FakeEntra)
    assert h.handle({"op": "status"}) == {"ok": False, "error": "not_configured"}


def test_configure_requires_authority_and_client(tmp_path):
    h = Holder(entra_factory=FakeEntra)
    base = {"op": "configure", "scopes": {"a": "api://a/x"}, "redirect_uri": "https://r/cb"}
    base["creds_dir"] = str(tmp_path / "c")
    assert h.handle({**base, "client_id": "c"})["error"] == "authority_and_client_id_required"
    assert (
        h.handle({**base, "authority": "https://l/t"})["error"]
        == "authority_and_client_id_required"
    )
    assert h.handle({**base, "authority": "https://l/t", "client_id": "c"}) == {"ok": True}


def test_configure_reports_an_unusable_creds_dir(tmp_path):
    h = Holder(entra_factory=FakeEntra)
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    reply = h.handle(
        {
            "op": "configure",
            "authority": "https://l/t",
            "client_id": "c",
            "scopes": {"a": "api://a/x"},
            "redirect_uri": "https://r/cb",
            "creds_dir": str(blocker / "creds"),
        }
    )
    assert reply["ok"] is False and reply["error"] == "creds_dir_unavailable"
    assert str(blocker / "creds") in reply["detail"]
    assert h.configured is False


def test_configure_is_refused_a_second_time(holder, tmp_path):
    """A caller that can reach the socket must not be able to point the
    stored refresh token at another authority."""
    begin = holder.handle({"op": "begin", "expected_user": "jdoe"})
    holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    reply = holder.handle(
        {
            "op": "configure",
            "authority": "https://evil.example/t",
            "client_id": "evil",
            "scopes": {"aifapim": "api://gw/access_as_user"},
            "redirect_uri": "https://evil.example/cb",
            "creds_dir": str(tmp_path / "evil"),
        }
    )
    assert reply == {"ok": False, "error": "already_configured"}
    assert holder.entra.authority == "https://login.example/tenant"
    holder.handle({"op": "refresh"})
    assert all(rt.startswith("rt-") for rt, _ in holder.entra.refreshed)
    assert not (tmp_path / "evil").exists()


def test_token_files_exist_empty_before_signin_and_are_rewritten_in_place(holder, tmp_path):
    """The sandbox bind-mounts the token file (its inode) at launch, so the
    files must exist from the start and a new token must land in the same
    inode, not in a renamed replacement."""
    for name in ("aifapim", "observability"):
        p = tmp_path / "creds" / name / "token"
        assert p.exists() and p.read_text() == ""
        assert oct(p.stat().st_mode & 0o777) == "0o600"
    assert oct((tmp_path / "creds").stat().st_mode & 0o777) == "0o700"
    p = tmp_path / "creds" / "aifapim" / "token"
    inode = p.stat().st_ino
    begin = holder.handle({"op": "begin", "expected_user": "jdoe"})
    holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    first = p.read_text()
    assert first and p.stat().st_ino == inode
    holder.handle({"op": "refresh"})
    assert p.read_text() != first and p.stat().st_ino == inode


def test_finish_fails_when_a_scope_refuses_the_refresh_token(holder, tmp_path):
    holder.entra.fail_scope_with = {"api://obs": "invalid_grant"}
    begin = holder.handle({"op": "begin", "expected_user": "jdoe"})
    reply = holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    assert reply["ok"] is False
    assert reply["error"] == "invalid_grant"
    status = holder.handle({"op": "status"})
    assert status["signed_in"] is False and status["account"] is None
    # Nothing half-signed-in is left behind.
    assert (tmp_path / "creds" / "aifapim" / "token").read_text() == ""


def test_no_role_on_an_api_is_not_a_sign_out(holder, tmp_path):
    holder.entra.no_role_scopes = {"api://obs"}
    begin = holder.handle({"op": "begin", "expected_user": "jdoe"})
    reply = holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    assert reply["ok"] is True
    status = holder.handle({"op": "status"})
    assert status["signed_in"] is True and status["last_error"] is None
    assert status["no_access"] == ["observability"]
    assert "observability" not in status["tokens"]
    assert (tmp_path / "creds" / "observability" / "token").read_text() == ""
    assert (tmp_path / "creds" / "aifapim" / "token").read_text() != ""
    # A role granted later is picked up by the next refresh.
    holder.entra.no_role_scopes = set()
    holder.handle({"op": "refresh"})
    status = holder.handle({"op": "status"})
    assert status["no_access"] == [] and "observability" in status["tokens"]
    assert (tmp_path / "creds" / "observability" / "token").read_text() != ""


def test_finish_refuses_an_old_state(holder, clock):
    begin = holder.handle({"op": "begin", "expected_user": "jdoe"})
    clock.t += 601
    reply = holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    assert reply == {"ok": False, "error": "expired_state"}


def test_logout_forgets_pending_signins(holder):
    begin = holder.handle({"op": "begin", "expected_user": "jdoe"})
    holder.handle({"op": "logout"})
    reply = holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    assert reply == {"ok": False, "error": "unknown_state"}


def test_unexpected_errors_do_not_escape(holder):
    assert holder.handle({"op": "finish", "code": "x", "state": ["not", "a", "string"]}) == {
        "ok": False,
        "error": "unknown_state",
    }
    reply = holder.handle({"op": "begin", "expected_user": {"a": object()}})
    assert reply.get("ok") is not False or reply["error"] == "internal"


def test_begin_builds_pkce_authorize_url(holder):
    reply = holder.handle({"op": "begin", "expected_user": "jdoe"})
    url = urllib.parse.urlparse(reply["authorize_url"])
    q = urllib.parse.parse_qs(url.query)
    assert url.path.endswith("/oauth2/v2.0/authorize")
    assert q["client_id"] == ["client-1"]
    assert q["response_type"] == ["code"]
    assert q["code_challenge_method"] == ["S256"]
    assert q["state"] == [reply["state"]]
    assert "prompt" not in q  # the router decides prompt= and login_hint=
    assert set(q["scope"][0].split()) == {
        "openid",
        "profile",
        "offline_access",
        "api://gw/access_as_user",
    }
    # The challenge matches the verifier the holder keeps for this state.
    verifier = holder._pending[reply["state"]][0]
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    assert q["code_challenge"] == [expected.decode()]


def test_finish_writes_tokens_and_keeps_refresh_token_private(holder, tmp_path):
    begin = holder.handle({"op": "begin", "expected_user": "jdoe"})
    reply = holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    assert reply["ok"], reply
    assert reply["account"]["username"] == "jdoe@example.org"
    assert set(reply["tokens"]) == {"aifapim", "observability"}
    for name in ("aifapim", "observability"):
        p = tmp_path / "creds" / name / "token"
        assert p.read_text().count(".") == 2
        assert oct(p.stat().st_mode & 0o777) == "0o600"
        assert oct(p.parent.stat().st_mode & 0o777) == "0o700"
    # Nothing in the reply or the status carries the refresh token.
    assert "rt-" not in json.dumps(reply)
    assert "rt-" not in json.dumps(holder.handle({"op": "status"}))
    # The observability token came from the refresh token, not a second code.
    assert len(holder.entra.redeemed) == 1
    assert holder.entra.refreshed[0][1] == "api://obs/access_as_user offline_access"


def test_finish_unknown_state(holder):
    assert holder.handle({"op": "finish", "code": "good-code", "state": "nope"}) == {
        "ok": False,
        "error": "unknown_state",
    }


def test_finish_bad_code_reports_entra_error(holder):
    begin = holder.handle({"op": "begin", "expected_user": "jdoe"})
    reply = holder.handle({"op": "finish", "code": "bad", "state": begin["state"]})
    assert reply == {"ok": False, "error": "invalid_grant", "detail": "bad code"}
    assert holder.handle({"op": "status"})["signed_in"] is False


def test_finish_refuses_another_account(holder, tmp_path):
    holder.entra = FakeEntra("https://login.example/tenant", "client-1")
    holder.entra.user = "someoneelse@example.org"
    begin = holder.handle({"op": "begin", "expected_user": "jdoe"})
    reply = holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    assert reply["ok"] is False
    assert reply["error"] == "wrong_account"
    assert holder.handle({"op": "status"})["signed_in"] is False
    assert (tmp_path / "creds" / "aifapim" / "token").read_text() == ""


@pytest.mark.parametrize(
    "user",
    [
        "jdoe@other.example",  # the same name in another domain
        "jdoe@example.org.other.example",
        "jdoe_other.example#EXT#@example.org",  # a guest's name in the tenant
        "jdoe",
        "@example.org",
    ],
)
def test_finish_refuses_the_same_name_anywhere_else(holder, user):
    holder.entra.user = user
    begin = holder.handle({"op": "begin", "expected_user": "jdoe"})
    reply = holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    assert reply["ok"] is False and reply["error"] == "wrong_account"
    assert holder.handle({"op": "status"})["signed_in"] is False


def test_the_domain_is_compared_without_case(holder):
    holder.entra.user = "JDoe@Example.ORG"
    begin = holder.handle({"op": "begin", "expected_user": "jdoe"})
    assert holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})["ok"]


def test_no_configured_domain_accepts_no_one(holder):
    holder.user_domains = []
    begin = holder.handle({"op": "begin", "expected_user": "jdoe"})
    reply = holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    assert reply["error"] == "wrong_account" and "no domain configured" in reply["detail"]


def test_a_begin_without_a_user_signs_no_one_in(holder):
    begin = holder.handle({"op": "begin"})
    reply = holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    assert reply["ok"] is False and reply["error"] == "wrong_account"


def test_tick_refreshes_only_when_near_expiry_and_rotates(holder, clock):
    begin = holder.handle({"op": "begin", "expected_user": "jdoe"})
    holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    n_refresh = len(holder.entra.refreshed)
    # 15 minutes later: tokens have 45 min left, above min_ttl, nothing to do.
    clock.t += 900
    holder.tick()
    assert len(holder.entra.refreshed) == n_refresh
    # 45 minutes in: 15 min left, below min_ttl: both refreshed with the
    # newest refresh token.
    clock.t += 1800
    holder.tick()
    assert len(holder.entra.refreshed) == n_refresh + 2
    used = [rt for rt, _ in holder.entra.refreshed[n_refresh:]]
    assert used[0] == f"rt-{n_refresh + 1}"  # rotated after the first refresh
    assert used[1] == f"rt-{n_refresh + 2}"


def test_dead_refresh_token_requires_new_signin(holder, clock):
    begin = holder.handle({"op": "begin", "expected_user": "jdoe"})
    holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    holder.entra.fail_refresh_with = "invalid_grant"
    reply = holder.handle({"op": "refresh"})
    assert reply["ok"] is True  # the op itself succeeded; status says more
    status = holder.handle({"op": "status"})
    assert status["signed_in"] is False
    assert status["last_error"]["error"] == "invalid_grant"


def test_logout_empties_files(holder, tmp_path):
    begin = holder.handle({"op": "begin", "expected_user": "jdoe"})
    holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    p = tmp_path / "creds" / "aifapim" / "token"
    inode = p.stat().st_ino
    assert holder.handle({"op": "logout"}) == {"ok": True}
    # Still mounted in the sandbox: emptied, not removed.
    assert p.exists() and p.read_text() == "" and p.stat().st_ino == inode
    assert holder.handle({"op": "status"})["signed_in"] is False


def test_serve_speaks_line_protocol(tmp_path):
    parent, child = socket.socketpair()
    holder = Holder(entra_factory=FakeEntra)
    t = threading.Thread(target=serve, args=(child, holder), daemon=True)
    t.start()
    f = parent.makefile("rwb", buffering=0)

    def call(req):
        f.write(json.dumps(req).encode() + b"\n")
        return json.loads(f.readline())

    assert call({"op": "status"}) == {"ok": False, "error": "not_configured"}
    assert call(
        {
            "op": "configure",
            "authority": "https://login.example/tenant",
            "client_id": "c",
            "scopes": {"aifapim": "api://gw/x"},
            "redirect_uri": "https://r/cb",
            "creds_dir": str(tmp_path),
            "user_domains": ["example.org"],
        }
    ) == {"ok": True}
    b = call({"op": "begin", "expected_user": "jdoe"})
    assert call({"op": "finish", "code": "good-code", "state": b["state"]})["ok"]
    f.write(b"not json\n")
    assert json.loads(f.readline()) == {"ok": False, "error": "bad_json"}
    f.write(b"[1, 2]\n")
    assert json.loads(f.readline()) == {"ok": False, "error": "bad_json"}
    f.close()  # the socket's fd stays open until every makefile() object is closed
    parent.close()
    t.join(timeout=5)
    assert not t.is_alive()


@pytest.mark.skipif(not os.path.exists("/proc/self/status"), reason="Linux only")
def test_harden_process_makes_child_non_dumpable():
    import subprocess
    import sys

    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "from n2snassistant.server.holder import harden_process; harden_process();"
            # PR_GET_DUMPABLE
            "import ctypes; libc=ctypes.CDLL(None); print(libc.prctl(3,0,0,0,0))",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "0"


# -- connections (GitHub, Slack) ------------------------------------------------

PROVIDERS = ["github", "slack", "jira"]


class FakeBroker:
    """The router's connection endpoints: records what the holder sent."""

    def __init__(self, base_url, hub_token):
        self.base_url = base_url
        self.hub_token = hub_token
        self.exchanged = []
        self.refreshed = []
        self.revoked = []
        self.fail = {}  # op -> BrokerError
        self.n = 0

    def _tokens(self, provider, expires_in=3600):
        self.n += 1
        return {
            "access_token": f"{provider}-access-{self.n}",
            "refresh_token": f"{provider}-refresh-{self.n}",
            "expires_in": expires_in,
        }

    def exchange(self, provider, code, verifier):
        self.exchanged.append((provider, code, verifier))
        if "exchange" in self.fail:
            raise self.fail["exchange"]
        return {**self._tokens(provider), "login": f"user-of-{provider}"}

    def refresh(self, provider, refresh_token):
        self.refreshed.append((provider, refresh_token))
        if "refresh" in self.fail:
            raise self.fail["refresh"]
        return self._tokens(provider)

    def revoke(self, provider, access_token):
        self.revoked.append((provider, access_token))
        if "revoke" in self.fail:
            raise self.fail["revoke"]
        return {"ok": True}


CONNECTIONS = {
    "broker_url": "https://assistant.example/_assistant",
    "hub_token": "hub-token",
    "providers": {
        "github": {
            "client_id": "Iv-gh",
            "authorize_url": "https://github.example/login/oauth/authorize",
            "redirect_uri": "https://assistant.example/_assistant/github/callback",
        },
        "slack": {
            "client_id": "slack-client",
            "authorize_url": "https://slack.example/oauth/v2/authorize",
            "redirect_uri": "https://assistant.example/_assistant/slack/callback",
            "query": {"user_scope": "channels:read,users:read"},
        },
        "jira": {
            "client_id": "jira-client",
            "authorize_url": "https://auth.example/authorize",
            "redirect_uri": "https://assistant.example/_assistant/jira/callback",
            "query": {
                "audience": "api.example",
                "scope": "read:jira-work offline_access",
                "response_type": "code",
                "prompt": "consent",
            },
        },
    },
}


@pytest.fixture
def conns(tmp_path, clock):
    h = Holder(entra_factory=FakeEntra, now=clock, broker_factory=FakeBroker)
    reply = h.handle(
        {
            "op": "configure",
            "client_id": "client-1",
            "authority": "https://login.example/tenant",
            "scopes": {"aifapim": "api://gw/access_as_user"},
            "redirect_uri": "https://assistant.example/_assistant/callback",
            "creds_dir": str(tmp_path / "creds"),
            "min_ttl": 1800,
            "refresh_interval": 900,
            "user_domains": ["example.org"],
            "connections": CONNECTIONS,
        }
    )
    assert reply == {"ok": True}
    return h


def _connect(h, provider, code="the-code"):
    begin = h.handle({"op": "connect_begin", "provider": provider})
    reply = h.handle(
        {"op": "connect_finish", "provider": provider, "code": code, "state": begin["state"]}
    )
    return begin, reply


def _file(tmp_path, provider):
    return tmp_path / "creds" / provider / "token"


def test_connections_are_off_without_configuration(holder):
    assert holder.handle({"op": "connect_begin", "provider": "github"}) == {
        "ok": False,
        "error": "unknown_provider",
    }
    assert "connections" not in holder.handle({"op": "status"})


def test_an_unconfigured_provider_is_refused(conns):
    for op in ("connect_begin", "connect_finish", "connect_refresh", "connect_logout"):
        assert conns.handle({"op": op, "provider": "gitlab"})["error"] == "unknown_provider"


@pytest.mark.parametrize("provider", PROVIDERS)
def test_begin_is_a_pkce_authorize_url(conns, provider):
    begin = conns.handle({"op": "connect_begin", "provider": provider})
    cfg = CONNECTIONS["providers"][provider]
    url = urllib.parse.urlparse(begin["authorize_url"])
    q = urllib.parse.parse_qs(url.query)
    assert url.geturl().startswith(cfg["authorize_url"] + "?")
    assert q["client_id"] == [cfg["client_id"]]
    assert q["redirect_uri"] == [cfg["redirect_uri"]]
    assert q["state"] == [begin["state"]]
    assert q["code_challenge_method"] == ["S256"]
    assert "client_secret" not in q
    assert q.get("user_scope") == (["channels:read,users:read"] if provider == "slack" else None)
    if provider == "jira":
        assert q["audience"] == ["api.example"] and q["prompt"] == ["consent"]
        assert q["scope"] == ["read:jira-work offline_access"] and q["response_type"] == ["code"]


def test_token_files_exist_empty_from_the_start(conns, tmp_path):
    for provider in PROVIDERS:
        assert _file(tmp_path, provider).read_text() == ""


@pytest.mark.parametrize("provider", PROVIDERS)
def test_finish_sends_the_verifier_and_writes_the_token(conns, tmp_path, provider):
    begin, reply = _connect(conns, provider)
    assert reply == {"ok": True, "login": f"user-of-{provider}"}
    _, code, verifier = conns.broker.exchanged[0]
    assert code == "the-code"
    challenge = urllib.parse.parse_qs(urllib.parse.urlparse(begin["authorize_url"]).query)[
        "code_challenge"
    ][0]
    digest = hashlib.sha256(verifier.encode()).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == challenge
    assert _file(tmp_path, provider).read_text() == f"{provider}-access-1"
    status = conns.handle({"op": "status"})
    assert status["connections"][provider]["connected"] is True
    assert status["connections"][provider]["login"] == f"user-of-{provider}"
    assert f"{provider}-access-1" not in json.dumps(status)
    assert f"{provider}-refresh-1" not in json.dumps(status)


def test_providers_are_independent(conns, tmp_path):
    _connect(conns, "github")
    status = conns.handle({"op": "status"})["connections"]
    assert status["github"]["connected"] is True and status["slack"]["connected"] is False
    assert _file(tmp_path, "slack").read_text() == ""
    _connect(conns, "slack")
    conns.handle({"op": "connect_logout", "provider": "github"})
    status = conns.handle({"op": "status"})["connections"]
    assert status["github"]["connected"] is False and status["slack"]["connected"] is True
    assert _file(tmp_path, "slack").read_text().startswith("slack-access-")


def test_a_state_belongs_to_its_provider(conns):
    begin = conns.handle({"op": "connect_begin", "provider": "github"})
    reply = conns.handle(
        {"op": "connect_finish", "provider": "slack", "code": "c", "state": begin["state"]}
    )
    assert reply["error"] == "unknown_state" and conns.broker.exchanged == []


@pytest.mark.parametrize("provider", PROVIDERS)
def test_finish_refuses_an_unknown_or_old_state(conns, clock, provider):
    reply = conns.handle(
        {"op": "connect_finish", "provider": provider, "code": "c", "state": "nope"}
    )
    assert reply["error"] == "unknown_state"
    begin = conns.handle({"op": "connect_begin", "provider": provider})
    clock.t += 601
    reply = conns.handle(
        {"op": "connect_finish", "provider": provider, "code": "c", "state": begin["state"]}
    )
    assert reply["error"] == "expired_state"
    assert conns.broker.exchanged == []


def test_a_state_is_single_use(conns):
    begin, _ = _connect(conns, "slack")
    again = conns.handle(
        {"op": "connect_finish", "provider": "slack", "code": "c", "state": begin["state"]}
    )
    assert again["error"] == "unknown_state" and len(conns.broker.exchanged) == 1


@pytest.mark.parametrize("provider", PROVIDERS)
def test_an_exchange_error_leaves_nothing_connected(conns, tmp_path, provider):
    conns.broker.fail["exchange"] = BrokerError("wrong_workspace", "not nsls2")
    _, reply = _connect(conns, provider)
    assert reply["ok"] is False and reply["error"] == "wrong_workspace"
    assert _file(tmp_path, provider).read_text() == ""
    status = conns.handle({"op": "status"})["connections"][provider]
    assert status["connected"] is False and status["error"]["error"] == "wrong_workspace"


@pytest.mark.parametrize("provider", PROVIDERS)
def test_refresh_keeps_the_newest_token_in_the_same_file(conns, tmp_path, clock, provider):
    _connect(conns, provider)
    path = _file(tmp_path, provider)
    inode = path.stat().st_ino
    conns.tick()  # expires in 3600 s, min_ttl 1800: nothing to do yet
    assert conns.broker.refreshed == []
    clock.t += 2000
    conns.tick()
    assert conns.broker.refreshed == [(provider, f"{provider}-refresh-1")]
    assert path.read_text() == f"{provider}-access-2" and path.stat().st_ino == inode
    clock.t += 2000
    conns.tick()
    assert conns.broker.refreshed[-1] == (provider, f"{provider}-refresh-2")


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_refresh_failure_keeps_the_connection(conns, tmp_path, clock, provider):
    _connect(conns, provider)
    conns.broker.fail["refresh"] = BrokerError("request_failed", "router down")
    clock.t += 2000
    conns.tick()
    status = conns.handle({"op": "status"})["connections"][provider]
    assert status["connected"] is True and status["error"]["error"] == "request_failed"
    assert _file(tmp_path, provider).read_text() == f"{provider}-access-1"
    conns.broker.fail.clear()
    clock.t += 1000
    conns.tick()
    assert conns.handle({"op": "status"})["connections"][provider]["error"] is None
    assert _file(tmp_path, provider).read_text() == f"{provider}-access-2"


@pytest.mark.parametrize(
    ("provider", "error"),
    [
        ("github", "bad_refresh_token"),
        ("slack", "invalid_refresh_token"),
        ("slack", "token_revoked"),
    ],
)
def test_a_dead_refresh_token_disconnects(conns, tmp_path, clock, provider, error):
    _connect(conns, provider)
    conns.broker.fail["refresh"] = BrokerError(error, "gone")
    clock.t += 2000
    conns.tick()
    status = conns.handle({"op": "status"})["connections"][provider]
    assert status["connected"] is False and status["error"]["error"] == error
    assert _file(tmp_path, provider).read_text() == ""


def test_a_failed_refresh_is_not_repeated_within_one_attempt(conns, clock):
    _connect(conns, "slack")
    conns.broker.fail["refresh"] = BrokerError("request_failed", "answer lost")
    clock.t += 2000
    conns.tick()
    assert len(conns.broker.refreshed) == 1


@pytest.mark.parametrize("provider", PROVIDERS)
def test_renew_now_refreshes_a_fresh_token(conns, tmp_path, provider):
    _connect(conns, provider)
    reply = conns.handle({"op": "connect_refresh", "provider": provider})
    assert reply["ok"] is True
    assert conns.broker.refreshed == [(provider, f"{provider}-refresh-1")]
    assert _file(tmp_path, provider).read_text() == f"{provider}-access-2"


@pytest.mark.parametrize(("provider", "revoked"), [("slack", True), ("github", False)])
def test_a_refresh_revokes_the_old_slack_token(conns, tmp_path, provider, revoked):
    # Slack keeps the previous access token valid; Disconnect revokes only the
    # newest, so the old one is revoked once the new one is in the file.
    _connect(conns, provider)
    conns.handle({"op": "connect_refresh", "provider": provider})
    assert _file(tmp_path, provider).read_text() == f"{provider}-access-2"
    assert conns.broker.revoked == ([(provider, f"{provider}-access-1")] if revoked else [])


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_second_connect_revokes_the_token_it_replaces(conns, tmp_path, provider):
    _connect(conns, provider)
    _connect(conns, provider)
    assert _file(tmp_path, provider).read_text() == f"{provider}-access-2"
    assert conns.broker.revoked == [(provider, f"{provider}-access-1")]


def test_renew_now_needs_a_connection(conns):
    reply = conns.handle({"op": "connect_refresh", "provider": "slack"})
    assert reply == {"ok": False, "error": "not_connected"}
    assert conns.broker.refreshed == []


def test_renew_now_reports_a_dead_token(conns, tmp_path):
    _connect(conns, "slack")
    conns.broker.fail["refresh"] = BrokerError("invalid_refresh_token", "used")
    reply = conns.handle({"op": "connect_refresh", "provider": "slack"})
    assert reply["ok"] is False and reply["error"] == "invalid_refresh_token"
    assert _file(tmp_path, "slack").read_text() == ""


@pytest.mark.parametrize("provider", PROVIDERS)
def test_logout_revokes_and_empties_the_file(conns, tmp_path, provider):
    _connect(conns, provider)
    assert conns.handle({"op": "connect_logout", "provider": provider}) == {"ok": True}
    assert conns.broker.revoked == [(provider, f"{provider}-access-1")]
    assert _file(tmp_path, provider).read_text() == ""
    assert conns.handle({"op": "status"})["connections"][provider]["connected"] is False


def test_logout_works_when_the_revoke_fails(conns, tmp_path):
    _connect(conns, "slack")
    conns.broker.fail["revoke"] = BrokerError("unreachable", "gone")
    assert conns.handle({"op": "connect_logout", "provider": "slack"}) == {"ok": True}
    assert _file(tmp_path, "slack").read_text() == ""


def test_entra_logout_disconnects_every_provider(conns, tmp_path):
    _connect(conns, "github")
    _connect(conns, "slack")
    conns.handle({"op": "logout"})
    assert sorted(conns.broker.revoked) == [
        ("github", "github-access-1"),
        ("slack", "slack-access-2"),
    ]
    assert _file(tmp_path, "github").read_text() == _file(tmp_path, "slack").read_text() == ""


def test_connections_are_refreshed_without_an_entra_sign_in(conns):
    _connect(conns, "slack")
    assert conns.seconds_to_tick() < 3600


def _sign_in(h):
    begin = h.handle({"op": "begin", "expected_user": "jdoe"})
    assert h.handle({"op": "finish", "code": "good-code", "state": begin["state"]})["ok"]


def _broken(*_):
    raise OSError("no space left on device")


def test_a_failed_file_write_keeps_the_refresh_interval(holder, clock):
    _sign_in(holder)
    clock.t += 2000
    holder.store.write = _broken
    with pytest.raises(OSError):
        holder.tick()
    assert holder.seconds_to_tick() == 900


def test_a_new_holder_empties_the_files_of_a_crashed_one_in_place(tmp_path):
    from n2snassistant.server.holder import TokenStore

    path = tmp_path / "creds" / "aifapim" / "token"
    store = TokenStore(str(tmp_path / "creds"), ["aifapim"])
    store.write("aifapim", "old-token")
    inode = path.stat().st_ino
    TokenStore(str(tmp_path / "creds"), ["aifapim"])
    assert path.read_text() == "" and path.stat().st_ino == inode


def test_a_dead_refresh_token_empties_every_token_file(holder, tmp_path, clock):
    _sign_in(holder)
    files = [tmp_path / "creds" / n / "token" for n in ("aifapim", "observability")]
    assert all(f.read_text() for f in files)
    holder.entra.fail_refresh_with = "invalid_grant"
    clock.t += 2000
    holder.tick()
    status = holder.handle({"op": "status"})
    assert status["signed_in"] is False and status["tokens"] == {}
    assert [f.read_text() for f in files] == ["", ""]
    # The next sign-in fetches every API again, not only the first.
    holder.entra.fail_refresh_with = None
    _sign_in(holder)
    assert all(f.read_text() for f in files)


@pytest.mark.parametrize("op", ["connect_logout", "logout"])
def test_a_disconnect_forgets_connects_started_in_another_tab(conns, op):
    begin = conns.handle({"op": "connect_begin", "provider": "github"})
    conns.handle({"op": op, "provider": "github"})
    reply = conns.handle(
        {"op": "connect_finish", "provider": "github", "code": "c", "state": begin["state"]}
    )
    assert reply["error"] == "unknown_state" and conns.broker.exchanged == []


def test_a_failed_write_after_a_refresh_keeps_the_new_refresh_token(conns, tmp_path, clock):
    _connect(conns, "github")
    clock.t += 2000
    write = conns.store.write
    conns.store.write = _broken
    with pytest.raises(OSError):
        conns.tick()
    # The provider has replaced the refresh token: the new one is the one to use.
    conns.store.write = write
    clock.t += 901
    conns.tick()
    assert conns.broker.refreshed == [
        ("github", "github-refresh-1"),
        ("github", "github-refresh-2"),
    ]
    assert _file(tmp_path, "github").read_text() == "github-access-3"


def test_a_token_file_that_cannot_be_emptied_does_not_keep_the_dead_session(
    holder, tmp_path, clock
):
    _sign_in(holder)
    holder.entra.fail_refresh_with = "invalid_grant"
    clock.t += 2000
    clear = holder.store.clear
    holder.store.clear = _broken
    with pytest.raises(OSError):
        holder.tick()
    assert holder.tokens == {}
    holder.store.clear = clear
    holder.entra.fail_refresh_with = None
    _sign_in(holder)
    assert all((tmp_path / "creds" / n / "token").read_text() for n in ("aifapim", "observability"))


# -- usage ------------------------------------------------------------------

USAGE = {
    "tier": "standard",
    "day": {
        "limit": 5_000_000,
        "used": 1_250_000,
        "quota_used": 1_250_000,
        "resets": "2026-12-28T05:00:00Z",
    },
    "month": {
        "limit": 100_000_000,
        "used": None,
        "quota_used": None,
        "resets": "2027-01-01T05:00:00Z",
    },
    "cost": {"currency": "USD", "day": 64.23, "month": 3459.55},
    "note": "Example note",
    "as_of": "2026-12-27T15:00:00Z",
}


class FakeGateway(BaseHTTPRequestHandler):
    """Answers with the class's `reply`: (status, headers, body)."""

    reply = (200, {"Content-Type": "application/json"}, json.dumps(USAGE).encode())
    seen: list = []

    trickle = 0.0

    def do_GET(self):
        type(self).seen.append((self.path, dict(self.headers)))
        status, headers, body = type(self).reply
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not self.trickle:
            return self.wfile.write(body)
        for i in range(len(body)):
            self.wfile.write(body[i : i + 1])
            self.wfile.flush()
            time.sleep(self.trickle)

    def log_message(self, *args):
        pass


@pytest.fixture
def gateway():
    handler = type("Gateway", (FakeGateway,), {"seen": []})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    # A slow answer is not waited for at the end of the test.
    server.daemon_threads, server.block_on_close = True, False
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    handler.url = f"http://127.0.0.1:{server.server_port}/usage/me"
    yield handler
    server.shutdown()
    server.server_close()


def _usage_holder(tmp_path, clock, usage_url):
    h = Holder(entra_factory=FakeEntra, now=clock)
    reply = h.handle(
        {
            "op": "configure",
            "client_id": "client-1",
            "authority": "https://login.example/tenant",
            "scopes": {"aifapim": "api://gw/access_as_user"},
            "redirect_uri": "https://assistant.example/_assistant/callback",
            "creds_dir": str(tmp_path / "creds"),
            "user_domains": ["example.org"],
            "usage_url": usage_url,
        }
    )
    return h, reply


@pytest.fixture
def signed_in(tmp_path, clock, gateway):
    h, reply = _usage_holder(tmp_path, clock, gateway.url)
    assert reply == {"ok": True}
    _sign_in(h)
    return h


def test_usage_sends_the_gateway_token_as_bearer_to_the_configured_address(
    signed_in, gateway, tmp_path
):
    reply = signed_in.handle({"op": "usage"})
    assert reply == {"ok": True, "usage": USAGE}
    ((path, headers),) = gateway.seen
    token = (tmp_path / "creds" / "aifapim" / "token").read_text()
    assert path == "/usage/me" and headers["Authorization"] == f"Bearer {token}"
    assert "x-api-key" not in {k.lower() for k in headers}


def test_usage_keeps_only_the_agreed_fields(signed_in, gateway, tmp_path):
    extra = {
        **USAGE,
        "caller": "jdoe@example.org",
        "tier": "standard\x1b[31m" + "x" * 500,
        "day": {**USAGE["day"], "used": True, "extra": 1},
        "month": "not a period",
    }
    gateway.reply = (200, {}, json.dumps(extra).encode())
    usage = signed_in.handle({"op": "usage"})["usage"]
    assert set(usage) == {"tier", "day", "month", "cost", "note", "as_of"}
    assert usage["tier"] == ("standard[31m" + "x" * 500)[:200]
    assert usage["day"] == {
        "limit": 5_000_000,
        "used": None,
        "quota_used": 1_250_000,
        "resets": USAGE["day"]["resets"],
    }
    assert usage["month"] == {"limit": None, "used": None, "quota_used": None, "resets": None}
    token = (tmp_path / "creds" / "aifapim" / "token").read_text()
    assert token not in json.dumps(signed_in.handle({"op": "status"}))


def test_usage_quota_used_falls_back_to_used_only_when_the_gateway_sends_none(signed_in, gateway):
    day = {"limit": 100, "used": 5000, "resets": None}
    for sent, expected in (
        ({}, 5000),
        ({"quota_used": 40}, 40),
        ({"quota_used": None}, None),
        ({"quota_used": -1.0e999}, None),
        ({"quota_used": -1}, None),
        ({"quota_used": 0}, 0),
        ({"quota_used": "9"}, None),
    ):
        signed_in._usage_cache = None
        gateway.reply = (200, {}, json.dumps({**USAGE, "day": {**day, **sent}}).encode())
        got = signed_in.handle({"op": "usage"})["usage"]["day"]
        assert got["quota_used"] == expected and got["used"] == 5000


def test_usage_cost_keeps_only_usd_figures_and_counts(signed_in, gateway):
    cases = (
        (
            {**USAGE["cost"], "estimated": True, "unpriced_models": 8},
            USAGE["cost"],
        ),
        ({"currency": "EUR", "day": 1, "month": 1}, None),
        ("x", None),
        (
            {"currency": "USD", "day": "1", "month": -0.5, "extra": 1},
            {"currency": "USD", "day": None, "month": -0.5},
        ),
    )
    for sent, expected in cases:
        signed_in._usage_cache = None
        gateway.reply = (200, {}, json.dumps({**USAGE, "cost": sent}).encode())
        assert signed_in.handle({"op": "usage"})["usage"]["cost"] == expected


def test_usage_negative_limit_and_used_are_dropped(signed_in, gateway):
    day = {"limit": -100, "used": -5, "resets": None}
    gateway.reply = (200, {}, json.dumps({**USAGE, "day": day}).encode())
    got = signed_in.handle({"op": "usage"})["usage"]["day"]
    assert (got["limit"], got["used"], got["quota_used"]) == (None, None, None)


def test_usage_without_an_address_is_not_configured(holder):
    _sign_in(holder)
    assert holder.handle({"op": "usage"}) == {"ok": False, "error": "not_configured"}


def test_usage_needs_a_sign_in(tmp_path, clock, gateway):
    h, _ = _usage_holder(tmp_path, clock, gateway.url)
    assert h.handle({"op": "usage"}) == {"ok": False, "error": "not_signed_in"}
    _sign_in(h)
    h.handle({"op": "logout"})
    assert h.handle({"op": "usage"}) == {"ok": False, "error": "not_signed_in"}
    assert gateway.seen == []


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ((429, {"Retry-After": "30"}, b"{}"), {"ok": False, "error": "rate_limited"}),
        (
            (403, {}, json.dumps({"error": {"code": "key_blocked", "message": "m"}}).encode()),
            {"ok": False, "error": "blocked"},
        ),
        (
            (403, {"Content-Type": "text/html"}, b"<html>The request is blocked.</html>"),
            {"ok": False, "error": "unavailable", "status": 403},
        ),
        (
            (404, {}, b'{"error": "secret detail"}'),
            {"ok": False, "error": "unavailable", "status": 404},
        ),
        ((200, {}, b"<html>not json</html>"), {"ok": False, "error": "unavailable", "status": 200}),
        ((200, {}, b"[1, 2]"), {"ok": False, "error": "unavailable", "status": 200}),
        (
            (302, {"Location": "https://elsewhere.example.org/"}, b""),
            {"ok": False, "error": "unavailable", "status": 302},
        ),
    ],
)
def test_usage_refusals_say_what_without_the_body(signed_in, gateway, reply, expected):
    gateway.reply = reply
    assert signed_in.handle({"op": "usage"}) == expected
    assert len(gateway.seen) == 1


def test_usage_is_kept_a_minute(signed_in, gateway, clock):
    assert signed_in.handle({"op": "usage"})["ok"]
    gateway.reply = (429, {}, b"{}")
    clock.t += 59
    assert signed_in.handle({"op": "usage"})["ok"] and len(gateway.seen) == 1
    clock.t += 2
    assert signed_in.handle({"op": "usage"}) == {"ok": False, "error": "rate_limited"}
    assert len(gateway.seen) == 2


def test_an_unreachable_gateway_is_unavailable(signed_in):
    signed_in.usage.url = "http://127.0.0.1:9/usage/me"
    reply = signed_in.handle({"op": "usage"})
    assert reply["ok"] is False and reply["error"] == "unavailable"


def test_the_usage_address_must_be_https(tmp_path, clock):
    h, reply = _usage_holder(tmp_path, clock, "http://gateway.example.org/usage/me")
    assert reply["ok"] is False and reply["error"] == "bad_usage_url"
    assert h.configured is False
    h, reply = _usage_holder(tmp_path, clock, "https://gateway.example.org/usage/me")
    assert reply == {"ok": True} and h.usage.url == "https://gateway.example.org/usage/me"


def test_the_usage_address_cannot_be_set_twice(signed_in, gateway, tmp_path):
    reply = signed_in.handle(
        {
            "op": "configure",
            "authority": "https://login.example/tenant",
            "client_id": "client-1",
            "scopes": {"aifapim": "api://gw/access_as_user"},
            "redirect_uri": "https://assistant.example/_assistant/callback",
            "creds_dir": str(tmp_path / "creds"),
            "usage_url": "https://evil.example.org/usage/me",
        }
    )
    assert reply == {"ok": False, "error": "already_configured"}
    assert signed_in.usage.url == gateway.url


def test_a_slow_answer_is_given_up_after_the_timeout_in_all(signed_in, gateway):
    """Each byte arrives well within the per-read timeout, the whole answer
    does not: the holder must not wait for it."""
    gateway.trickle = 0.05
    signed_in.usage.timeout = 1.0
    started = time.monotonic()
    reply = signed_in.handle({"op": "usage"})
    assert time.monotonic() - started < 2
    assert reply == {"ok": False, "error": "unavailable", "detail": "timeout"}


@pytest.mark.parametrize("again", ["logout", "signin"])
def test_a_new_session_does_not_see_the_last_ones_usage(signed_in, gateway, again):
    assert signed_in.handle({"op": "usage"})["ok"]
    gateway.reply = (403, {}, json.dumps({"error": {"code": "key_blocked"}}).encode())
    if again == "logout":
        signed_in.handle({"op": "logout"})
    _sign_in(signed_in)
    assert signed_in.handle({"op": "usage"}) == {"ok": False, "error": "blocked"}
    assert len(gateway.seen) == 2


def test_no_second_request_while_a_given_up_one_is_still_answered(signed_in, gateway, clock):
    gateway.trickle = 0.05
    signed_in.usage.timeout = 0.5
    assert signed_in.handle({"op": "usage"})["detail"] == "timeout"
    clock.t += 61
    assert signed_in.handle({"op": "usage"}) == {
        "ok": False,
        "error": "unavailable",
        "detail": "busy",
    }
    assert len(gateway.seen) == 1


def test_numbers_that_cannot_be_shown_are_dropped(signed_in, gateway):
    body = (
        b'{"tier": "t", "day": {"limit": NaN, "used": Infinity, "resets": null},'
        b' "month": {"limit": 1e400, "used": ' + b"9" * 400 + b"}}"
    )
    gateway.reply = (200, {}, body)
    usage = signed_in.handle({"op": "usage"})["usage"]
    empty = {"limit": None, "used": None, "quota_used": None, "resets": None}
    assert usage["day"] == empty
    assert usage["month"] == empty
