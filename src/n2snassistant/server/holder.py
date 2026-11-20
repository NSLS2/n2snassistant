"""The token holder: a child process that keeps the user's Entra ID refresh
token in memory only, and writes short-lived access-token files for the
NSLS-II APIs in the layout n2c-token uses (`<creds_dir>/<name>/token`).

Why a separate process. The Jupyter server runs terminals and kernels as the
same user, and on Saturn any process of a user may ptrace another one of theirs
(`kernel.yama.ptrace_scope = 0`). The holder calls `prctl(PR_SET_DUMPABLE, 0)`
first thing, which makes it unreadable through ptrace and `/proc/<pid>/mem` for
every process of the same uid without CAP_SYS_PTRACE, and disables core dumps.
The Jupyter server only ever sees the PKCE *challenge*, the authorization code
(useless without the verifier, which never leaves this process) and the public
facts about the tokens (who, until when).

Protocol. The parent passes one end of a `socketpair()` as an inherited file
descriptor. Messages are JSON objects, one per line, request then reply:

    {"op": "configure", ...settings...}           -> {"ok": true}
    {"op": "begin", "expected_user": "jdoe"}      -> {"authorize_url": ..., "state": ...}
    {"op": "finish", "code": ..., "state": ...}   -> {"ok": true, "account": {...}}
                                                  or {"ok": false, "error": ...}
    {"op": "status"}                              -> {"signed_in": bool, "account": ..., ...}
    {"op": "refresh"}                             -> {"ok": true, "tokens": {...}}
    {"op": "logout"}                              -> {"ok": true}

Between requests the holder refreshes tokens whose remaining life is below
`min_ttl` seconds, every `refresh_interval` seconds, and exits when the parent
closes the socket (so nothing outlives the Jupyter server).

Entra. Authorization code with PKCE (S256) for a public client, then refresh
token grants for each API scope, as n2c-token does with MSAL. Only the token
endpoint of the configured authority is ever contacted. Redirects are refused.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import resource
import secrets
import select
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

PR_SET_DUMPABLE = 4
DEFAULT_TENANT = "89561e60-dc75-4c28-a1c9-2e8d8870196b"
DEFAULT_AUTHORITY = "https://login.microsoftonline.com/" + DEFAULT_TENANT
OIDC_SCOPES = ("openid", "profile", "offline_access")


def harden_process() -> None:
    """Make this process unreadable to other processes of the same user."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
            err = ctypes.get_errno()
            raise OSError(err, "prctl(PR_SET_DUMPABLE, 0) failed: " + os.strerror(err))


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _jwt_claims(token: str) -> dict:
    """Decode the payload of a JWT without verifying it (the token came from
    the token endpoint over TLS; it is read only for display and a sanity
    check of the account, never trusted for access control here)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError):
        return {}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


class EntraClient:
    """The token endpoint of one authority, for one public client."""

    def __init__(self, authority: str, client_id: str, timeout: float = 20.0):
        authority = authority.rstrip("/")
        parsed = urllib.parse.urlparse(authority)
        loopback = parsed.hostname in ("127.0.0.1", "localhost", "::1")
        if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
            # Plain http only to a fake on this machine (tests).
            raise ValueError(f"authority must be https (got {authority!r})")
        self.authority = authority
        self.client_id = client_id
        self.timeout = timeout
        # The default opener honours http(s)_proxy from the environment, which
        # the compute nodes need to reach Entra.
        self._opener = urllib.request.build_opener(_NoRedirect)

    @property
    def authorize_endpoint(self) -> str:
        return self.authority + "/oauth2/v2.0/authorize"

    @property
    def token_endpoint(self) -> str:
        return self.authority + "/oauth2/v2.0/token"

    def _post(self, form: dict) -> dict:
        body = urllib.parse.urlencode(form).encode("ascii")
        req = urllib.request.Request(  # noqa: S310 (scheme checked in __init__)
            self.token_endpoint,
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read().decode("utf-8"))
            except ValueError:
                err = {}
            raise EntraError(
                err.get("error", f"http_{e.code}"),
                err.get("error_description", str(e)),
            ) from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise EntraError("request_failed", str(e)) from None

    def redeem_code(self, code: str, verifier: str, redirect_uri: str, scope: str) -> dict:
        return self._post(
            {
                "client_id": self.client_id,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
                "scope": scope,
            }
        )

    def refresh(self, refresh_token: str, scope: str) -> dict:
        return self._post(
            {
                "client_id": self.client_id,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "scope": scope,
            }
        )


class EntraError(Exception):
    def __init__(self, error: str, description: str = ""):
        super().__init__(error)
        self.error = error
        self.description = description


class TokenStore:
    """Writes `<creds_dir>/<name>/token`, private, atomically."""

    def __init__(self, creds_dir: str):
        self.creds_dir = creds_dir

    def path(self, name: str) -> str:
        return os.path.join(self.creds_dir, name, "token")

    def write(self, name: str, token: str) -> str:
        d = os.path.join(self.creds_dir, name)
        os.makedirs(d, mode=0o700, exist_ok=True)
        os.chmod(d, 0o700)
        fd, tmp = tempfile.mkstemp(prefix=".token.", dir=d)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(token)
            os.replace(tmp, self.path(name))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return self.path(name)

    def remove(self, name: str) -> None:
        try:
            os.unlink(self.path(name))
        except FileNotFoundError:
            pass


class Holder:
    """State machine behind the protocol. Pure enough to test without a
    process: `handle()` takes a request dict and returns a reply dict, and
    `tick()` does the periodic refresh."""

    def __init__(self, entra_factory=EntraClient, now=time.time):
        self._entra_factory = entra_factory
        self._now = now
        self.configured = False
        self.entra: EntraClient | None = None
        self.store: TokenStore | None = None
        self.scopes: dict[str, str] = {}
        self.signin_api = ""
        self.redirect_uri = ""
        self.min_ttl = 30 * 60
        self.refresh_interval = 15 * 60
        self.verify_claim = "preferred_username"
        # pending sign-in: state -> (verifier, expected_user, started_at)
        self._pending: dict[str, tuple[str, str, float]] = {}
        self._refresh_token: str | None = None
        self.account: dict | None = None
        # name -> {"expires_at": float, "path": str}
        self.tokens: dict[str, dict] = {}
        self.last_error: dict | None = None
        self._next_tick = 0.0

    # -- protocol -----------------------------------------------------------

    def handle(self, req: dict) -> dict:
        op = req.get("op")
        try:
            if op == "configure":
                return self._configure(req)
            if not self.configured:
                return {"ok": False, "error": "not_configured"}
            if op == "begin":
                return self._begin(req)
            if op == "finish":
                return self._finish(req)
            if op == "status":
                return self._status()
            if op == "refresh":
                self._refresh_all(force=True)
                return {"ok": True, "tokens": self._public_tokens()}
            if op == "logout":
                self._logout()
                return {"ok": True}
            return {"ok": False, "error": "unknown_op", "detail": str(op)}
        except EntraError as e:
            self.last_error = {"error": e.error, "detail": e.description, "at": self._now()}
            return {"ok": False, "error": e.error, "detail": e.description}

    def _configure(self, req: dict) -> dict:
        self.entra = self._entra_factory(
            req.get("authority") or DEFAULT_AUTHORITY, req["client_id"]
        )
        self.store = TokenStore(req["creds_dir"])
        self.scopes = dict(req["scopes"])
        if not self.scopes:
            return {"ok": False, "error": "no_scopes"}
        self.signin_api = req.get("signin_api") or next(iter(self.scopes))
        if self.signin_api not in self.scopes:
            return {"ok": False, "error": "bad_signin_api"}
        self.redirect_uri = req["redirect_uri"]
        self.min_ttl = int(req.get("min_ttl", self.min_ttl))
        self.refresh_interval = int(req.get("refresh_interval", self.refresh_interval))
        self.verify_claim = req.get("verify_claim", self.verify_claim)
        self.configured = True
        return {"ok": True}

    def _begin(self, req: dict) -> dict:
        verifier = _b64url(secrets.token_bytes(64))
        challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
        state = _b64url(secrets.token_bytes(24))
        now = self._now()
        # Forget sign-ins that were never finished.
        self._pending = {s: p for s, p in self._pending.items() if now - p[2] < 600}
        self._pending[state] = (verifier, req.get("expected_user", ""), now)
        query = {
            "client_id": self.entra.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "response_mode": "query",
            "scope": " ".join((*OIDC_SCOPES, self.scopes[self.signin_api])),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        url = self.entra.authorize_endpoint + "?" + urllib.parse.urlencode(query)
        return {"authorize_url": url, "state": state}

    def _finish(self, req: dict) -> dict:
        state = req.get("state", "")
        pending = self._pending.pop(state, None)
        if pending is None:
            return {"ok": False, "error": "unknown_state"}
        verifier, expected_user, _ = pending
        scope = " ".join((*OIDC_SCOPES, self.scopes[self.signin_api]))
        result = self.entra.redeem_code(req.get("code", ""), verifier, self.redirect_uri, scope)
        account = self._account_from(result)
        if expected_user and not self._same_user(account, expected_user):
            # Tokens for someone else than the Hub user: never kept.
            return {
                "ok": False,
                "error": "wrong_account",
                "detail": f"signed in as {account.get('username')!r}, expected {expected_user!r}",
            }
        if "refresh_token" not in result:
            return {"ok": False, "error": "no_refresh_token"}
        self._refresh_token = result["refresh_token"]
        self.account = account
        self._store_access(self.signin_api, result)
        # The other APIs come from the refresh token.
        self._refresh_all(force=False, only_missing=True)
        self._next_tick = self._now() + self.refresh_interval
        return {"ok": True, "account": self.account, "tokens": self._public_tokens()}

    def _status(self) -> dict:
        return {
            "signed_in": self._refresh_token is not None,
            "account": self.account,
            "tokens": self._public_tokens(),
            "last_error": self.last_error,
        }

    def _logout(self) -> None:
        self._refresh_token = None
        self.account = None
        for name in list(self.tokens):
            self.store.remove(name)
        self.tokens = {}

    # -- tokens -------------------------------------------------------------

    def _account_from(self, result: dict) -> dict:
        claims = _jwt_claims(result.get("id_token", "")) or _jwt_claims(
            result.get("access_token", "")
        )
        return {
            "username": claims.get(self.verify_claim) or claims.get("upn"),
            "name": claims.get("name"),
            "oid": claims.get("oid"),
            "tid": claims.get("tid"),
        }

    @staticmethod
    def _same_user(account: dict, expected_user: str) -> bool:
        username = (account.get("username") or "").lower()
        local = username.split("@", 1)[0]
        return bool(local) and local == expected_user.lower()

    def _store_access(self, name: str, result: dict) -> None:
        token = result.get("access_token")
        if not token:
            raise EntraError("no_access_token", f"no access token for {name}")
        expires_at = self._now() + float(result.get("expires_in", 3600))
        path = self.store.write(name, token)
        self.tokens[name] = {"expires_at": expires_at, "path": path}
        if result.get("refresh_token"):
            # Entra rotates refresh tokens; the newest one is the one to keep.
            self._refresh_token = result["refresh_token"]

    def _refresh_all(self, force: bool, only_missing: bool = False) -> None:
        if self._refresh_token is None:
            return
        errors = []
        now = self._now()
        for name, scope in self.scopes.items():
            current = self.tokens.get(name)
            if only_missing and current is not None:
                continue
            if not force and current is not None and current["expires_at"] - now > self.min_ttl:
                continue
            try:
                result = self.entra.refresh(self._refresh_token, scope + " offline_access")
                self._store_access(name, result)
            except EntraError as e:
                errors.append((name, e))
                if e.error in ("invalid_grant", "interaction_required"):
                    # The refresh token itself is dead: a new sign-in is needed.
                    self.last_error = {"error": e.error, "detail": e.description, "at": now}
                    self._refresh_token = None
                    self.account = None
                    break
        if errors and self._refresh_token is not None:
            name, e = errors[0]
            self.last_error = {"error": e.error, "detail": f"{name}: {e.description}", "at": now}

    def _public_tokens(self) -> dict:
        return {
            name: {"expires_at": t["expires_at"], "path": t["path"]}
            for name, t in self.tokens.items()
        }

    # -- periodic -----------------------------------------------------------

    def seconds_to_tick(self) -> float:
        if self._refresh_token is None:
            return 3600.0
        return max(0.0, self._next_tick - self._now())

    def tick(self) -> None:
        if self._refresh_token is None:
            return
        if self._now() >= self._next_tick:
            try:
                self._refresh_all(force=False)
            except EntraError as e:
                self.last_error = {"error": e.error, "detail": e.description, "at": self._now()}
            self._next_tick = self._now() + self.refresh_interval


def serve(sock: socket.socket, holder: Holder | None = None) -> None:
    """Run the protocol on `sock` until the parent closes it."""
    holder = holder or Holder()
    buf = b""
    while True:
        timeout = holder.seconds_to_tick()
        ready, _, _ = select.select([sock], [], [], min(timeout, 60.0))
        if ready:
            chunk = sock.recv(65536)
            if not chunk:
                return
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if not line.strip():
                    continue
                try:
                    req = json.loads(line)
                except ValueError:
                    reply = {"ok": False, "error": "bad_json"}
                else:
                    reply = holder.handle(req)
                sock.sendall(json.dumps(reply).encode("utf-8") + b"\n")
        holder.tick()


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        sys.stderr.write("usage: python -m n2snassistant.server.holder FD\n")
        return 2
    harden_process()
    fd = int(argv[0])
    sock = socket.socket(fileno=fd)
    try:
        serve(sock)
    finally:
        sock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
