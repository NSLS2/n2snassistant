"""The token holder: a child process that keeps the user's Entra ID refresh
token in memory only, and writes short-lived access-token files for the
NSLS-II APIs in the layout n2c-token uses (`<creds_dir>/<name>/token`).

Why a separate process. The Jupyter server runs terminals and kernels as the
same user. The holder calls `prctl(PR_SET_DUMPABLE, 0)`, which keeps its memory
from the user's other processes (ptrace, `/proc/<pid>/mem`) and disables core
dumps. The Jupyter server only ever sees the PKCE *challenge*, the
authorization code (useless without the verifier, which never leaves this
process) and the public facts about the tokens (who, until when), and the
protocol below gives it no way to move a credential: the holder is configured
once (authority, client, scopes, directory) before any credential exists and
refuses to be configured again.

Protocol. The parent passes one end of a `socketpair()` as an inherited file
descriptor. Messages are JSON objects, one per line, request then reply:

    {"op": "configure", ...settings...}           -> {"ok": true}
    {"op": "begin", "expected_user": "jdoe"}      -> {"authorize_url": ..., "state": ...}
    {"op": "finish", "code": ..., "state": ...}   -> {"ok": true, "account": {...}}
                                                  or {"ok": false, "error": ...}
    {"op": "status"}                              -> {"signed_in": bool, "account": ..., ...}
    {"op": "refresh"}                             -> {"ok": true, "tokens": {...}}
    {"op": "logout"}                              -> {"ok": true}
    {"op": "connect_begin", "provider": "github", "expected_user": "jdoe"}
                                                  -> {"authorize_url": ..., "state": ...}
    {"op": "connect_finish", "provider": ..., "code": ..., "state": ...}
                                                  -> {"ok": true, "login": ...} or {"ok": false}
    {"op": "connect_refresh", "provider": ...}    -> {"ok": true} (renew now) or {"ok": false}
    {"op": "connect_logout", "provider": ...}     -> {"ok": true}
    {"op": "usage"}                               -> {"ok": true, "usage": {...}}
                                                  or {"ok": false, "error": ...}

Between requests the holder refreshes tokens whose remaining life is below
`min_ttl` seconds, every `refresh_interval` seconds, and exits when the parent
closes the socket (so nothing outlives the Jupyter server).

Entra. Authorization code with PKCE (S256) for a public client, then refresh
token grants for each API scope, as n2c-token does with MSAL. Only the token
endpoint of the configured authority is ever contacted for Entra. Redirects are
refused.

Usage (optional). With `usage_url` configured (the AI gateway's `/usage/me`),
the `usage` op asks it with the signin_api access token as a Bearer token and
returns only the agreed figures (tier, today's and this month's tokens and
limits, what counts against each limit, their reset times, the cost, a note, as_of):
never the token, nor the body of an error. That address is the only other one
contacted, fixed at configure time like the authority. An answer is kept
USAGE_CACHE seconds, until a sign-out or a new sign-in (the gateway limits calls
per caller, and the sandbox's plugin counts against the same caller), and one
call waits at most USAGE_TIMEOUT seconds in all (the request runs in a thread of
its own), so a slow gateway cannot hold up a sign-in behind it.

Connections (optional: GitHub, Slack). A GitHub App's user token needs the
app's client secret to redeem the code and to refresh, Slack may want its own
for a refresh, and a secret must not be in a user's job. So this process keeps
the PKCE verifier and the tokens, as for Entra, and asks the router (which
holds the secrets) to do the three calls that need them, with the Hub API token
of this server. The only address it contacts for a provider is the router's.
The Jupyter server sees the code and the login name, never a token. A
provider's refresh token is used once (it is replaced by every refresh), so a
refresh is never repeated within one attempt.

A connection of kind "entra" (Microsoft 365) needs no secret: it is another
Entra public client, so this process redeems the code and refreshes at the same
token endpoint as for the sign-in, with that client's ID, and never asks the
router. Nothing is kept unless the token is what was asked for: the tenant, the
audience (Microsoft Graph), the client, only the delegated scopes configured
(no application role) and the same person as the Hub user. A disconnect drops
the refresh token and empties the file.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import math
import os
import resource
import secrets
import select
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

PR_SET_DUMPABLE = 4
OIDC_SCOPES = ("openid", "profile", "offline_access")
# A sign-in that is not finished within this time is forgotten.
PENDING_MAX_AGE = 600.0
# One token-endpoint request. The parent's call timeout must cover
# (number of scopes + 1) of these; see holder_client.TokenHolderClient.
ENTRA_TIMEOUT = 15.0
# One call to the router's connection endpoints: the router checks the Hub token (30 s),
# and an exchange makes up to three calls to the provider (20 s each: Slack's code, its
# auth.test, and the revoke of a token it refuses), plus a margin.
CONNECTION_TIMEOUT = 95.0
# Providers whose previous access token stays valid after a refresh (Slack: up
# to 12 hours) and whose revoke ends only that token: it is revoked once the
# new one is in the file, so Disconnect leaves no older token working.
REVOKE_AFTER_REFRESH = {"slack"}
# A refresh answered with one of these is final: connecting again is the only way.
DEAD_REFRESH = {"bad_refresh_token", "invalid_refresh_token", "token_revoked", "wrong_organization"}
# The same for a direct Entra connection, and for a token that is no longer what was agreed.
DEAD_DIRECT = {"invalid_grant", "interaction_required", "unexpected_token", "wrong_account"}
GRAPH_AUDIENCES = ("https://graph.microsoft.com", "00000003-0000-0000-c000-000000000000")
# Scopes Entra adds to every Graph token next to the ones that were asked for.
OIDC_IN_TOKEN = {"openid", "profile", "email"}
USAGE_TIMEOUT = 5.0
USAGE_CACHE = 60.0
USAGE_MAX_BODY = 64 * 1024
USAGE_MAX_TEXT = 200


def harden_process() -> None:
    """Make this process unreadable to other processes of the same user."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
            err = ctypes.get_errno()
            raise OSError(err, "prctl(PR_SET_DUMPABLE, 0) failed: " + os.strerror(err))


def proxy_shown() -> str:
    """The https proxy as scheme://host:port, never its user name or password."""
    proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or ""
    if not proxy:
        return ""
    try:
        u = urllib.parse.urlsplit(proxy if "://" in proxy else "http://" + proxy)
        port = f":{u.port}" if u.port else ""
    except ValueError:
        return "(unparsable)"
    return f"{u.scheme}://{u.hostname or ''}{port}"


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

    def __init__(self, authority: str, client_id: str, timeout: float = ENTRA_TIMEOUT):
        authority = authority.rstrip("/")
        parsed = urllib.parse.urlparse(authority)
        loopback = parsed.hostname in ("127.0.0.1", "localhost", "::1")
        if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
            # Plain http only to a fake on this machine (tests).
            raise ValueError(f"authority must be https (got {authority!r})")
        self.authority = authority
        self.client_id = client_id
        self.timeout = timeout
        # The default opener honours http(s)_proxy from the environment.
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
                err.get("error_codes") or [],
            ) from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            # A proxy the node cannot reach looks like a plain timeout; name it.
            proxy = proxy_shown()
            detail = f"{e} (via https_proxy={proxy})" if proxy else str(e)
            raise EntraError("request_failed", detail) from None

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
    def __init__(self, error: str, description: str = "", error_codes: list | None = None):
        super().__init__(error)
        self.error = error
        self.description = description
        self.error_codes = error_codes or []

    @property
    def no_role(self) -> bool:
        """AADSTS50105: the user holds no role on this API. Entra answers it
        with invalid_grant, but the refresh token is fine."""
        return 50105 in self.error_codes or "AADSTS50105" in self.description


class BrokerError(EntraError):
    """An error from the router's connection endpoints (the provider's own error names)."""


class Broker:
    """The router's connection endpoints, called with this server's Hub API token."""

    def __init__(self, base_url: str, hub_token: str, timeout: float = CONNECTION_TIMEOUT):
        base_url = base_url.rstrip("/")
        parsed = urllib.parse.urlparse(base_url)
        loopback = parsed.hostname in ("127.0.0.1", "localhost", "::1")
        if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
            raise ValueError(f"the router must be https (got {base_url!r})")
        self.base_url = base_url
        self._hub_token = hub_token
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirect)

    def _post(self, provider: str, op: str, body: dict) -> dict:
        req = urllib.request.Request(  # noqa: S310 (scheme checked in __init__)
            f"{self.base_url}/{provider}/{op}",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"token {self._hub_token}",
                "Content-Type": "application/json",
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
            raise BrokerError(
                err.get("error", f"http_{e.code}"), err.get("detail", str(e))
            ) from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise BrokerError("request_failed", str(e)) from None

    def exchange(self, provider: str, code: str, verifier: str) -> dict:
        return self._post(provider, "exchange", {"code": code, "code_verifier": verifier})

    def refresh(self, provider: str, refresh_token: str) -> dict:
        return self._post(provider, "refresh", {"refresh_token": refresh_token})

    def revoke(self, provider: str, access_token: str) -> dict:
        return self._post(provider, "revoke", {"access_token": access_token})


def _text(value) -> str | None:
    if not isinstance(value, str):
        return None
    return "".join(c for c in value if c.isprintable())[:USAGE_MAX_TEXT]


def _number(value) -> int | float | None:
    # json.loads accepts NaN, Infinity and integers no float can hold; the
    # Server page divides these, so only finite numbers a float can hold pass.
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


def _count(value) -> int | float | None:
    # A token count or limit is never negative.
    number = _number(value)
    return number if number is not None and number >= 0 else None


def _period(value) -> dict:
    value = value if isinstance(value, dict) else {}
    used = _count(value.get("used"))
    # `quota_used` is what counts against the limit (prompt and completion
    # tokens); `used` also holds Claude cache tokens. A gateway that sends no
    # `quota_used` is an older one, where `used` was that same figure; one that
    # sends it as null or as something odd is never replaced by `used`.
    quota_used = _count(value["quota_used"]) if "quota_used" in value else used
    return {
        "limit": _count(value.get("limit")),
        "used": used,
        "quota_used": quota_used,
        "resets": _text(value.get("resets")),
    }


def _cost(value) -> dict | None:
    # List-price cost in USD, an estimate.
    if not isinstance(value, dict) or value.get("currency") != "USD":
        return None
    return {
        "currency": "USD",
        "day": _number(value.get("day")),
        "month": _number(value.get("month")),
    }


class GatewayUsage:
    """The gateway's usage address, asked about the token's own owner."""

    def __init__(self, url: str, timeout: float = USAGE_TIMEOUT):
        parsed = urllib.parse.urlparse(url)
        loopback = parsed.hostname in ("127.0.0.1", "localhost", "::1")
        if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
            raise ValueError(f"usage_url must be https (got {url!r})")
        self.url = url
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirect)
        self._worker: threading.Thread | None = None

    def get(self, access_token: str) -> dict:
        # urllib's timeout is per socket read: a gateway that sends its answer
        # a byte at a time would hold the holder (and every sign-in behind it)
        # far longer. The call runs aside and is given up after `timeout` in all.
        # One that was given up may still be reading: no second one starts
        # until it ends, so they cannot pile up.
        if self._worker is not None and self._worker.is_alive():
            return {"ok": False, "error": "unavailable", "detail": "busy"}
        reply: dict = {}
        self._worker = threading.Thread(
            target=lambda: reply.update(self._get(access_token)), daemon=True
        )
        self._worker.start()
        self._worker.join(self.timeout)
        if self._worker.is_alive() or not reply:
            return {"ok": False, "error": "unavailable", "detail": "timeout"}
        return reply

    def _get(self, access_token: str) -> dict:
        req = urllib.request.Request(  # noqa: S310 (scheme checked in __init__)
            self.url,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                status, body = resp.status, resp.read(USAGE_MAX_BODY)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                return {"ok": False, "error": "rate_limited"}
            if e.code == 403:
                try:
                    err = json.loads(e.read(USAGE_MAX_BODY)).get("error")
                except (ValueError, AttributeError):
                    err = None
                if isinstance(err, dict) and err.get("code") == "key_blocked":
                    return {"ok": False, "error": "blocked"}
            return {"ok": False, "error": "unavailable", "status": e.code}
        except (urllib.error.URLError, OSError) as e:
            return {"ok": False, "error": "unavailable", "detail": type(e).__name__}
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if status != 200 or not isinstance(data, dict):
            return {"ok": False, "error": "unavailable", "status": status}
        return {
            "ok": True,
            "usage": {
                "tier": _text(data.get("tier")),
                "day": _period(data.get("day")),
                "month": _period(data.get("month")),
                "cost": _cost(data.get("cost")),
                "note": _text(data.get("note")),
                "as_of": _text(data.get("as_of")),
            },
        }


class Connection:
    """The state of one provider: tokens in memory, the pending connects."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.direct = cfg.get("kind") == "entra"
        # state -> (verifier, started_at, expected_user)
        self.pending: dict[str, tuple[str, float, str]] = {}
        self.refresh: str | None = None
        self.access: str | None = None
        self.login: str | None = None
        self.oid: str | None = None
        self.entra: EntraClient | None = None
        self.expires_at = 0.0
        self.error: dict | None = None


class TokenStore:
    """Keeps `<creds_dir>/<name>/token` for every API.

    The sandbox launcher bind-mounts each token *file* (the inode) when the
    sandbox starts and expects it to be rewritten in place: a rename would
    leave the sandbox with the old inode and a token that expires an hour
    later. So every file is created, empty, as soon as the store is made (an
    empty token is mounted and filled in later, which the launcher allows),
    and a new token overwrites the same file. The directories are private
    (0700) up to and including `creds_dir`; the parent is the per-job
    directory the site provides.
    """

    def __init__(self, creds_dir: str, names: list[str]):
        self.creds_dir = creds_dir
        self.names = list(names)
        self._prepare()

    def _prepare(self) -> None:
        os.makedirs(self.creds_dir, mode=0o700, exist_ok=True)
        os.chmod(self.creds_dir, 0o700)
        for name in self.names:
            d = os.path.join(self.creds_dir, name)
            os.makedirs(d, mode=0o700, exist_ok=True)
            os.chmod(d, 0o700)
            # Emptied in place, so a holder that replaces a crashed one starts
            # without the old tokens and a mount of the file keeps its inode.
            fd = os.open(self.path(name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.fchmod(fd, 0o600)
            os.close(fd)

    def path(self, name: str) -> str:
        return os.path.join(self.creds_dir, name, "token")

    def write(self, name: str, token: str) -> str:
        path = self.path(name)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            data = token.encode("ascii")
            while data:
                n = os.write(fd, data)
                data = data[n:]
            os.fsync(fd)
        finally:
            os.close(fd)
        return path

    def clear(self, name: str) -> None:
        """Empty the file (it stays mounted; an empty token is refused by the
        plugin as not a token)."""
        fd = os.open(self.path(name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)


class Holder:
    """State machine behind the protocol. Pure enough to test without a
    process: `handle()` takes a request dict and returns a reply dict, and
    `tick()` does the periodic refresh."""

    def __init__(self, entra_factory=EntraClient, now=time.time, broker_factory=Broker):
        self._entra_factory = entra_factory
        self._broker_factory = broker_factory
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
        # The domains (after the "@") an Entra name may have; none: nobody
        # passes _same_user.
        self.user_domains: list[str] = []
        self.tenant_id = ""
        # pending sign-in: state -> (verifier, expected_user, started_at)
        self._pending: dict[str, tuple[str, str, float]] = {}
        self._refresh_token: str | None = None
        self.account: dict | None = None
        # name -> {"expires_at": float, "path": str}
        self.tokens: dict[str, dict] = {}
        self.no_access: set[str] = set()
        self.last_error: dict | None = None
        self._next_tick = 0.0
        # Connections (optional): configured when `configure` carries "connections".
        self.broker: Broker | None = None
        self.conns: dict[str, Connection] = {}
        self.usage: GatewayUsage | None = None
        # (when, reply) of the last usage call
        self._usage_cache: tuple[float, dict] | None = None

    # -- protocol -----------------------------------------------------------

    def handle(self, req: dict) -> dict:
        op = req.get("op")
        try:
            if op == "configure":
                if self.configured:
                    # Never again: a second configuration could point the
                    # stored refresh token at another authority.
                    return {"ok": False, "error": "already_configured"}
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
                for name in self.conns:
                    self._disconnect(name)
                return {"ok": True}
            if op in ("connect_begin", "connect_finish", "connect_refresh", "connect_logout"):
                if req.get("provider") not in self.conns:
                    return {"ok": False, "error": "unknown_provider"}
                return getattr(self, "_" + op)(req["provider"], req)
            if op == "usage":
                return self._usage()
            return {"ok": False, "error": "unknown_op", "detail": str(op)}
        except EntraError as e:
            self.last_error = {"error": e.error, "detail": e.description, "at": self._now()}
            return {"ok": False, "error": e.error, "detail": e.description}
        except Exception as e:  # noqa: BLE001
            # A bad request or a failing disk must not end the process: the
            # refresh token lives here and nowhere else.
            self.last_error = {"error": "internal", "detail": str(e), "at": self._now()}
            return {"ok": False, "error": "internal", "detail": type(e).__name__}

    def _configure(self, req: dict) -> dict:
        authority, client_id = req.get("authority"), req.get("client_id")
        if not authority or not client_id:
            return {"ok": False, "error": "authority_and_client_id_required"}
        scopes = dict(req["scopes"])
        if not scopes or not all(isinstance(v, str) and v for v in scopes.values()):
            return {"ok": False, "error": "no_scopes"}
        signin_api = req.get("signin_api") or next(iter(scopes))
        if signin_api not in scopes:
            return {"ok": False, "error": "bad_signin_api"}
        if not isinstance(req.get("redirect_uri"), str) or not req["redirect_uri"]:
            return {"ok": False, "error": "redirect_uri_required"}
        connections = req.get("connections") or {}
        providers = connections.get("providers") or {}
        try:
            usage = GatewayUsage(req["usage_url"]) if req.get("usage_url") else None
        except ValueError as e:
            return {"ok": False, "error": "bad_usage_url", "detail": str(e)}
        try:
            store = TokenStore(req["creds_dir"], [*scopes, *providers])
        except OSError as e:
            # The per-job directory the site provides is missing or not ours
            # (the prolog did not run, or the path is wrong): say so plainly,
            # the user otherwise only sees "not signed in".
            return {
                "ok": False,
                "error": "creds_dir_unavailable",
                "detail": f"{req['creds_dir']}: {e.strerror or e}",
            }
        self.entra = self._entra_factory(authority, client_id)
        self.store = store
        self.usage = usage
        self.scopes = scopes
        self.signin_api = signin_api
        self.redirect_uri = req["redirect_uri"]
        self.min_ttl = int(req.get("min_ttl", self.min_ttl))
        self.refresh_interval = int(req.get("refresh_interval", self.refresh_interval))
        self.verify_claim = str(req.get("verify_claim", self.verify_claim))
        self.user_domains = [str(d).lower() for d in req.get("user_domains") or []]
        if providers:
            self.conns = {name: Connection(dict(cfg)) for name, cfg in providers.items()}
            self.tenant_id = authority.rstrip("/").rsplit("/", 1)[-1]
            for conn in self.conns.values():
                if conn.direct:
                    conn.entra = self._entra_factory(authority, conn.cfg["client_id"])
            self.broker = self._broker_factory(connections["broker_url"], connections["hub_token"])
        self.configured = True
        return {"ok": True}

    def _begin(self, req: dict) -> dict:
        verifier = _b64url(secrets.token_bytes(64))
        challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
        state = _b64url(secrets.token_bytes(24))
        now = self._now()
        # Forget sign-ins that were never finished.
        self._pending = {s: p for s, p in self._pending.items() if now - p[2] < PENDING_MAX_AGE}
        self._pending[state] = (verifier, str(req.get("expected_user", "")), now)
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
        if not isinstance(state, str):
            return {"ok": False, "error": "unknown_state"}
        pending = self._pending.pop(state, None)
        if pending is None:
            return {"ok": False, "error": "unknown_state"}
        verifier, expected_user, started = pending
        if self._now() - started > PENDING_MAX_AGE:
            return {"ok": False, "error": "expired_state"}
        scope = " ".join((*OIDC_SCOPES, self.scopes[self.signin_api]))
        result = self.entra.redeem_code(
            str(req.get("code", "")), verifier, self.redirect_uri, scope
        )
        account = self._account_from(result)
        if not self._same_user(account, expected_user):
            # Tokens for someone else than the Hub user: never kept.
            return {
                "ok": False,
                "error": "wrong_account",
                "detail": self._wrong_account(account, expected_user),
            }
        if "refresh_token" not in result:
            return {"ok": False, "error": "no_refresh_token"}
        self._refresh_token = result["refresh_token"]
        self.account = account
        self._usage_cache = None
        self._store_access(self.signin_api, result)
        # The other APIs come from the refresh token.
        self._refresh_all(force=False, only_missing=True)
        if self._refresh_token is None:
            # The refresh token was refused for one of them: not signed in.
            err = self.last_error or {"error": "refresh_failed", "detail": ""}
            self._logout()
            return {"ok": False, "error": err["error"], "detail": err.get("detail", "")}
        self._next_tick = self._now() + self.refresh_interval
        return {"ok": True, "account": self.account, "tokens": self._public_tokens()}

    def _status(self) -> dict:
        out = {
            "signed_in": self._refresh_token is not None,
            "account": self.account,
            "tokens": self._public_tokens(),
            "no_access": sorted(self.no_access),
            "last_error": self.last_error,
        }
        if self.conns:
            out["connections"] = {
                name: {
                    "connected": c.refresh is not None,
                    "login": c.login,
                    "expires_at": c.expires_at if c.refresh else None,
                    "error": c.error,
                }
                for name, c in self.conns.items()
            }
        return out

    def _usage(self) -> dict:
        if self.usage is None:
            return {"ok": False, "error": "not_configured"}
        token = self.tokens.get(self.signin_api)
        if self._refresh_token is None or not token or token["expires_at"] <= self._now():
            return {"ok": False, "error": "not_signed_in"}
        if self._usage_cache and self._now() - self._usage_cache[0] < USAGE_CACHE:
            return self._usage_cache[1]
        reply = self.usage.get(token["access"])
        self._usage_cache = (self._now(), reply)
        return reply

    # -- connections ----------------------------------------------------------

    def _connect_begin(self, name: str, req: dict) -> dict:
        conn = self.conns[name]
        verifier = _b64url(secrets.token_bytes(64))
        challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
        state = _b64url(secrets.token_bytes(24))
        now = self._now()
        conn.pending = {s: p for s, p in conn.pending.items() if now - p[1] < PENDING_MAX_AGE}
        conn.pending[state] = (verifier, now, str(req.get("expected_user", "")))
        query = {
            "client_id": conn.cfg["client_id"],
            "redirect_uri": conn.cfg["redirect_uri"],
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            **conn.cfg.get("query", {}),
        }
        if conn.direct:
            query["response_type"] = "code"
            query["response_mode"] = "query"
            query["scope"] = " ".join((*OIDC_SCOPES, conn.cfg["scope"]))
            authorize_url = conn.entra.authorize_endpoint
        else:
            authorize_url = conn.cfg["authorize_url"]
        url = authorize_url + "?" + urllib.parse.urlencode(query)
        return {"authorize_url": url, "state": state}

    def _connect_finish(self, name: str, req: dict) -> dict:
        conn = self.conns[name]
        state = req.get("state", "")
        pending = conn.pending.pop(state, None) if isinstance(state, str) else None
        if pending is None:
            return {"ok": False, "error": "unknown_state"}
        verifier, started, expected_user = pending
        if self._now() - started > PENDING_MAX_AGE:
            return {"ok": False, "error": "expired_state"}
        try:
            if conn.direct:
                out = self._redeem_direct(conn, str(req.get("code", "")), verifier, expected_user)
            else:
                out = self.broker.exchange(name, str(req.get("code", "")), verifier)
        except EntraError as e:  # a BrokerError is one too
            conn.error = {"error": e.error, "detail": e.description, "at": self._now()}
            return {"ok": False, "error": e.error, "detail": e.description}
        old = conn.access
        self._store_connection(name, out)
        # A connect finished while connected (a second tab, another account)
        # replaces the token: the old one must not outlive Disconnect.
        if old and not conn.direct and old != conn.access:
            self._revoke(name, old)
        return {"ok": True, "login": conn.login}

    def _connect_refresh(self, name: str, req: dict) -> dict:
        """Renew now."""
        conn = self.conns[name]
        if conn.refresh is None:
            return {"ok": False, "error": "not_connected"}
        self._refresh_connection(name, force=True)
        if conn.error:
            return {"ok": False, "error": conn.error["error"], "detail": conn.error["detail"]}
        return {"ok": True, "expires_at": conn.expires_at}

    def _connect_logout(self, name: str, req: dict) -> dict:
        self._disconnect(name)
        return {"ok": True}

    def _store_connection(self, name: str, out: dict) -> None:
        conn = self.conns[name]
        # The provider has replaced the refresh token and only the newest works:
        # keep it, and who signed in (a direct connection checks every token
        # against it), before the file is written, so a failed write loses
        # nothing and the next pass (the expiry is not moved yet) renews with it.
        conn.refresh = out["refresh_token"]
        conn.login = out.get("login") or conn.login
        conn.oid = out.get("oid") or conn.oid
        self.store.write(name, out["access_token"])
        conn.access = out["access_token"]
        conn.expires_at = self._now() + float(out.get("expires_in", 3600))
        conn.error = None

    def _revoke(self, name: str, access: str) -> None:
        try:
            self.broker.revoke(name, access)
        except BrokerError:
            pass

    def _disconnect(self, name: str) -> None:
        """Forget the tokens and empty their file. The revoke is best effort:
        the router may be unreachable (a job that is ending)."""
        conn = self.conns[name]
        if conn.access and not conn.direct:
            self._revoke(name, conn.access)
        conn.refresh = conn.access = conn.login = conn.oid = None
        conn.expires_at = 0.0
        # A connect started in another tab must not finish afterwards.
        conn.pending = {}
        self.store.clear(name)

    def _refresh_connection(self, name: str, force: bool = False) -> None:
        conn = self.conns[name]
        if conn.refresh is None:
            return
        if not force and conn.expires_at - self._now() > self.min_ttl:
            return
        try:
            old = conn.access
            if conn.direct:
                out = self._refresh_direct(conn)
            else:
                out = self.broker.refresh(name, conn.refresh)
            self._store_connection(name, out)
            if name in REVOKE_AFTER_REFRESH and old and old != conn.access:
                self._revoke(name, old)
        except EntraError as e:  # a BrokerError is one too
            conn.error = {"error": e.error, "detail": e.description, "at": self._now()}
            if e.error in (DEAD_DIRECT if conn.direct else DEAD_REFRESH):
                self._disconnect(name)

    def _redeem_direct(
        self, conn: Connection, code: str, verifier: str, expected_user: str
    ) -> dict:
        scope = " ".join((*OIDC_SCOPES, conn.cfg["scope"]))
        result = conn.entra.redeem_code(code, verifier, conn.cfg["redirect_uri"], scope)
        account = self._account_from(result)
        if not self._same_user(account, expected_user):
            raise EntraError("wrong_account", self._wrong_account(account, expected_user))
        out = self._checked_direct(conn, result, account.get("oid"))
        out["login"] = account.get("username")
        out["oid"] = account.get("oid")
        return out

    def _refresh_direct(self, conn: Connection) -> dict:
        result = conn.entra.refresh(conn.refresh, conn.cfg["scope"] + " offline_access")
        return self._checked_direct(conn, result, conn.oid)

    def _checked_direct(self, conn: Connection, result: dict, oid: str | None) -> dict:
        """The token set of a direct connection, only if it is what was agreed."""
        access, refresh = result.get("access_token"), result.get("refresh_token")
        claims = _jwt_claims(access) if isinstance(access, str) else {}
        scopes = set(str(claims.get("scp", "")).split())
        extra = scopes - set(conn.cfg["scope"].split()) - OIDC_IN_TOKEN
        if not refresh or not claims:
            problem = "no refresh token or no readable access token"
        elif claims.get("tid") != self.tenant_id:
            problem = "the token is for another tenant"
        elif claims.get("aud") not in GRAPH_AUDIENCES:
            problem = "the token is not for Microsoft Graph"
        elif (claims.get("appid") or claims.get("azp")) != conn.cfg["client_id"]:
            problem = "the token was issued to another app"
        elif claims.get("roles") or claims.get("idtyp") == "app":
            problem = "the token has application permissions"
        elif not scopes or extra:
            problem = f"the token has scopes that were not asked for: {sorted(extra)}"
        elif not oid or claims.get("oid") != oid:
            problem = "the token is for another person than the one who signed in"
        else:
            return {
                "access_token": access,
                "refresh_token": refresh,
                "expires_in": result.get("expires_in", 3600),
            }
        raise EntraError("unexpected_token", problem)

    def _logout(self) -> None:
        self._refresh_token = None
        self.account = None
        self._usage_cache = None
        self._pending = {}
        self._forget_tokens()

    def _forget_tokens(self) -> None:
        # The memory first: a file that cannot be emptied must not keep the tokens
        # (and make the next sign-in skip the APIs whose tokens have expired).
        self.tokens = {}
        self.no_access = set()
        for name in self.scopes:
            self.store.clear(name)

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

    def _same_user(self, account: dict, expected_user: str) -> bool:
        """The Entra name is the Hub user's: the same local part, at one of
        the configured domains."""
        local, at, domain = (account.get("username") or "").lower().rpartition("@")
        return bool(local and at) and local == expected_user.lower() and domain in self.user_domains

    def _wrong_account(self, account: dict, expected_user: str) -> str:
        domains = " or ".join(f"@{d}" for d in self.user_domains) or "(no domain configured)"
        return f"signed in as {account.get('username')!r}, expected {expected_user!r} {domains}"

    def _store_access(self, name: str, result: dict) -> None:
        token = result.get("access_token")
        if not token:
            raise EntraError("no_access_token", f"no access token for {name}")
        expires_at = self._now() + float(result.get("expires_in", 3600))
        if result.get("refresh_token"):
            # Entra rotates refresh tokens; the newest one is the one to keep,
            # whether or not the file can be written.
            self._refresh_token = result["refresh_token"]
        path = self.store.write(name, token)
        self.tokens[name] = {"expires_at": expires_at, "path": path, "access": token}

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
                self.no_access.discard(name)
            except EntraError as e:
                if e.no_role:
                    # Like n2c-token: no role on this API is not a failure; the
                    # file stays empty and the other APIs carry on.
                    self.no_access.add(name)
                    self.tokens.pop(name, None)
                    self.store.clear(name)
                    continue
                errors.append((name, e))
                if e.error in ("invalid_grant", "interaction_required"):
                    # The refresh token itself is dead: a new sign-in is needed.
                    self.last_error = {
                        "error": e.error,
                        "detail": f"{name}: {e.description}",
                        "at": now,
                    }
                    self._refresh_token = None
                    self.account = None
                    # The tokens of the dead session go too: a later sign-in
                    # fetches every API again instead of trusting these.
                    self._forget_tokens()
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

    def _connected(self) -> bool:
        return any(c.refresh is not None for c in self.conns.values())

    def seconds_to_tick(self) -> float:
        if self._refresh_token is None and not self._connected():
            return 3600.0
        return max(0.0, self._next_tick - self._now())

    def tick(self) -> None:
        if self._refresh_token is None and not self._connected():
            return
        if self._now() >= self._next_tick:
            try:
                try:
                    self._refresh_all(force=False)
                except EntraError as e:
                    self.last_error = {"error": e.error, "detail": e.description, "at": self._now()}
                for name in self.conns:
                    self._refresh_connection(name)
            finally:
                # Also when a token file cannot be written: otherwise the
                # deadline stays past and the next pass is at once, forever.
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
                    if not isinstance(req, dict):
                        raise ValueError("not an object")
                except ValueError:
                    reply = {"ok": False, "error": "bad_json"}
                else:
                    reply = holder.handle(req)
                sock.sendall(json.dumps(reply).encode("utf-8") + b"\n")
        try:
            holder.tick()
        except Exception as e:  # noqa: BLE001
            holder.last_error = {"error": "internal", "detail": str(e), "at": holder._now()}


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
