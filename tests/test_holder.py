"""The token holder's state machine against a fake Entra token endpoint."""

import base64
import hashlib
import json
import os
import socket
import threading
import urllib.parse

import pytest

from n2snassistant.server.holder import EntraError, GitHubError, Holder, serve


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
    begin = holder.handle({"op": "begin"})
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
    begin = holder.handle({"op": "begin"})
    holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    first = p.read_text()
    assert first and p.stat().st_ino == inode
    holder.handle({"op": "refresh"})
    assert p.read_text() != first and p.stat().st_ino == inode


def test_finish_fails_when_a_scope_refuses_the_refresh_token(holder, tmp_path):
    holder.entra.fail_scope_with = {"api://obs": "invalid_grant"}
    begin = holder.handle({"op": "begin"})
    reply = holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    assert reply["ok"] is False
    assert reply["error"] == "invalid_grant"
    status = holder.handle({"op": "status"})
    assert status["signed_in"] is False and status["account"] is None
    # Nothing half-signed-in is left behind.
    assert (tmp_path / "creds" / "aifapim" / "token").read_text() == ""


def test_no_role_on_an_api_is_not_a_sign_out(holder, tmp_path):
    holder.entra.no_role_scopes = {"api://obs"}
    begin = holder.handle({"op": "begin"})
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
    begin = holder.handle({"op": "begin"})
    clock.t += 601
    reply = holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    assert reply == {"ok": False, "error": "expired_state"}


def test_logout_forgets_pending_signins(holder):
    begin = holder.handle({"op": "begin"})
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
    begin = holder.handle({"op": "begin"})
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


def test_tick_refreshes_only_when_near_expiry_and_rotates(holder, clock):
    begin = holder.handle({"op": "begin"})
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
    begin = holder.handle({"op": "begin"})
    holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    holder.entra.fail_refresh_with = "invalid_grant"
    reply = holder.handle({"op": "refresh"})
    assert reply["ok"] is True  # the op itself succeeded; status says more
    status = holder.handle({"op": "status"})
    assert status["signed_in"] is False
    assert status["last_error"]["error"] == "invalid_grant"


def test_logout_empties_files(holder, tmp_path):
    begin = holder.handle({"op": "begin"})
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


# -- GitHub -------------------------------------------------------------------


class FakeBroker:
    """The router's GitHub endpoints: records what the holder sent."""

    def __init__(self, base_url, hub_token):
        self.base_url = base_url
        self.hub_token = hub_token
        self.exchanged = []
        self.refreshed = []
        self.revoked = []
        self.fail = {}  # op -> GitHubError
        self.n = 0

    def _tokens(self, expires_in=3600):
        self.n += 1
        return {
            "access_token": f"ghu_{self.n}",
            "refresh_token": f"ghr_{self.n}",
            "expires_in": expires_in,
        }

    def exchange(self, code, verifier):
        self.exchanged.append((code, verifier))
        if "exchange" in self.fail:
            raise self.fail["exchange"]
        return {**self._tokens(), "login": "octocat"}

    def refresh(self, refresh_token):
        self.refreshed.append(refresh_token)
        if "refresh" in self.fail:
            raise self.fail["refresh"]
        return self._tokens()

    def revoke(self, access_token):
        self.revoked.append(access_token)
        if "revoke" in self.fail:
            raise self.fail["revoke"]
        return {"ok": True}


GITHUB = {
    "client_id": "Iv-gh",
    "authorize_url": "https://github.example/login/oauth/authorize",
    "redirect_uri": "https://assistant.example/_assistant/github/callback",
    "broker_url": "https://assistant.example/_assistant/github",
    "hub_token": "hub-token",
}


@pytest.fixture
def gh(tmp_path, clock):
    h = Holder(entra_factory=FakeEntra, now=clock, github_factory=FakeBroker)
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
            "github": GITHUB,
        }
    )
    assert reply == {"ok": True}
    return h


def _connect(gh, code="gh-code"):
    begin = gh.handle({"op": "github_begin"})
    reply = gh.handle({"op": "github_finish", "code": code, "state": begin["state"]})
    return begin, reply


def _token_file(tmp_path):
    return tmp_path / "creds" / "github" / "token"


def test_github_is_off_without_configuration(holder):
    assert holder.handle({"op": "github_begin"}) == {"ok": False, "error": "github_not_configured"}
    assert "github" not in holder.handle({"op": "status"})


def test_github_begin_is_a_pkce_authorize_url(gh):
    begin = gh.handle({"op": "github_begin"})
    url = urllib.parse.urlparse(begin["authorize_url"])
    q = urllib.parse.parse_qs(url.query)
    assert url.geturl().startswith("https://github.example/login/oauth/authorize?")
    assert q["client_id"] == ["Iv-gh"]
    assert q["redirect_uri"] == [GITHUB["redirect_uri"]]
    assert q["state"] == [begin["state"]]
    assert q["code_challenge_method"] == ["S256"]
    assert "client_secret" not in q


def test_github_token_file_exists_empty_from_the_start(gh, tmp_path):
    assert _token_file(tmp_path).read_text() == ""


def test_github_finish_sends_the_verifier_and_writes_the_token(gh, tmp_path):
    begin, reply = _connect(gh)
    assert reply == {"ok": True, "login": "octocat"}
    code, verifier = gh.github.exchanged[0]
    assert code == "gh-code"
    challenge = urllib.parse.parse_qs(urllib.parse.urlparse(begin["authorize_url"]).query)[
        "code_challenge"
    ][0]
    digest = hashlib.sha256(verifier.encode()).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == challenge
    assert _token_file(tmp_path).read_text() == "ghu_1"
    status = gh.handle({"op": "status"})
    assert status["github"]["connected"] is True and status["github"]["login"] == "octocat"
    assert "ghu_1" not in json.dumps(status) and "ghr_1" not in json.dumps(status)


def test_github_finish_refuses_an_unknown_or_old_state(gh, clock):
    assert gh.handle({"op": "github_finish", "code": "c", "state": "nope"})["error"] == (
        "unknown_state"
    )
    begin = gh.handle({"op": "github_begin"})
    clock.t += 601
    reply = gh.handle({"op": "github_finish", "code": "c", "state": begin["state"]})
    assert reply["error"] == "expired_state"
    assert gh.github.exchanged == []


def test_github_state_is_single_use(gh):
    begin, _ = _connect(gh)
    again = gh.handle({"op": "github_finish", "code": "c", "state": begin["state"]})
    assert again["error"] == "unknown_state" and len(gh.github.exchanged) == 1


def test_github_exchange_error_leaves_nothing_connected(gh, tmp_path):
    gh.github.fail["exchange"] = GitHubError("bad_verification_code", "no")
    _, reply = _connect(gh)
    assert reply["ok"] is False and reply["error"] == "bad_verification_code"
    assert _token_file(tmp_path).read_text() == ""
    status = gh.handle({"op": "status"})
    assert status["github"]["connected"] is False
    assert status["github"]["error"]["error"] == "bad_verification_code"


def test_github_refresh_keeps_the_newest_token_in_the_same_file(gh, tmp_path, clock):
    _connect(gh)
    path = _token_file(tmp_path)
    inode = path.stat().st_ino
    gh.tick()  # expires in 3600 s, min_ttl 1800: nothing to do yet
    assert gh.github.refreshed == []
    clock.t += 2000
    gh.tick()
    assert gh.github.refreshed == ["ghr_1"]
    assert path.read_text() == "ghu_2" and path.stat().st_ino == inode
    clock.t += 2000
    gh.tick()
    assert gh.github.refreshed == ["ghr_1", "ghr_2"]


def test_github_refresh_failure_keeps_the_connection(gh, tmp_path, clock):
    _connect(gh)
    gh.github.fail["refresh"] = GitHubError("request_failed", "router down")
    clock.t += 2000
    gh.tick()
    status = gh.handle({"op": "status"})["github"]
    assert status["connected"] is True and status["error"]["error"] == "request_failed"
    assert _token_file(tmp_path).read_text() == "ghu_1"
    gh.github.fail.clear()
    clock.t += 1000
    gh.tick()
    assert gh.handle({"op": "status"})["github"]["error"] is None
    assert _token_file(tmp_path).read_text() == "ghu_2"


def test_github_bad_refresh_token_disconnects(gh, tmp_path, clock):
    _connect(gh)
    gh.github.fail["refresh"] = GitHubError("bad_refresh_token", "expired")
    clock.t += 2000
    gh.tick()
    status = gh.handle({"op": "status"})["github"]
    assert status["connected"] is False and status["error"]["error"] == "bad_refresh_token"
    assert _token_file(tmp_path).read_text() == ""


def test_github_logout_revokes_and_empties_the_file(gh, tmp_path):
    _connect(gh)
    assert gh.handle({"op": "github_logout"}) == {"ok": True}
    assert gh.github.revoked == ["ghu_1"]
    assert _token_file(tmp_path).read_text() == ""
    assert gh.handle({"op": "status"})["github"]["connected"] is False


def test_github_logout_works_when_the_revoke_fails(gh, tmp_path):
    _connect(gh)
    gh.github.fail["revoke"] = GitHubError("unreachable", "gone")
    assert gh.handle({"op": "github_logout"}) == {"ok": True}
    assert _token_file(tmp_path).read_text() == ""


def test_entra_logout_also_disconnects_github(gh, tmp_path):
    _connect(gh)
    gh.handle({"op": "logout"})
    assert gh.github.revoked == ["ghu_1"] and _token_file(tmp_path).read_text() == ""


def test_github_is_refreshed_without_an_entra_sign_in(gh, clock):
    _connect(gh)
    assert gh.seconds_to_tick() < 3600
