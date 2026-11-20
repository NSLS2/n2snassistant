"""The token holder's state machine against a fake Entra token endpoint."""

import base64
import hashlib
import json
import os
import socket
import threading
import urllib.parse

import pytest

from n2snassistant.server.holder import EntraError, Holder, serve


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
        self.user = "jdoe@bnl.gov"
        self.fail_refresh_with = None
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
    assert reply["account"]["username"] == "jdoe@bnl.gov"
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
    holder.entra.user = "someoneelse@bnl.gov"
    begin = holder.handle({"op": "begin", "expected_user": "jdoe"})
    reply = holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    assert reply["ok"] is False
    assert reply["error"] == "wrong_account"
    assert holder.handle({"op": "status"})["signed_in"] is False
    assert not (tmp_path / "creds").exists()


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


def test_logout_removes_files(holder, tmp_path):
    begin = holder.handle({"op": "begin"})
    holder.handle({"op": "finish", "code": "good-code", "state": begin["state"]})
    assert holder.handle({"op": "logout"}) == {"ok": True}
    assert not (tmp_path / "creds" / "aifapim" / "token").exists()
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
