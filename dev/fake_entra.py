#!/usr/bin/env python
"""A fake Microsoft Entra ID for local tests: the two v2.0 endpoints the
holder and the router use.

    GET  /<tenant>/oauth2/v2.0/authorize   redirects straight back with a code
                                           (prompt=none honoured: with
                                           FAKE_ENTRA_NO_SESSION=1 it answers
                                           error=login_required instead)
    POST /<tenant>/oauth2/v2.0/token       authorization_code with PKCE check,
                                           refresh_token with rotation

The signed-in user is FAKE_ENTRA_USER (default jdoe@example.org). Tokens are
unsigned JWTs whose `aud` is the requested api:// resource. A request for plain
Microsoft Graph scopes (Mail.Read, ...) gets a Graph token for the Microsoft 365
client, as Entra gives one: tenant, `appid`, `upn`, the delegated `scp`. The
harness changes it through the test endpoint:

    POST /_test/graph   {"user": ..., "scp": ..., "roles": [...]}   (empty body resets)
    GET  /_test/state   {"graph_codes": n, "graph_refreshes": n, "usage_calls": n}

It also plays the AI gateway's usage address for the holder's `usage` op:

    GET  /usage/me      Bearer token for api://gateway: made-up figures; else 401
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.parse

from tornado import web

USER = os.environ.get("FAKE_ENTRA_USER", "jdoe@example.org")
CODES: dict[str, dict] = {}
REFRESH: dict[str, dict] = {}
# What the harness changed about the Graph tokens, and how many were made.
GRAPH: dict = {}
COUNTS = {"graph_codes": 0, "graph_refreshes": 0, "usage_calls": 0}
OIDC = {"openid", "profile", "offline_access"}


def b64(d: bytes) -> str:
    return base64.urlsafe_b64encode(d).rstrip(b"=").decode()


def jwt(claims: dict) -> str:
    return ".".join(
        (b64(b'{"alg":"none","typ":"JWT"}'), b64(json.dumps(claims).encode()), b64(b"x"))
    )


class Authorize(web.RequestHandler):
    def get(self, tenant):
        q = {k: self.get_argument(k, "") for k in self.request.arguments}
        redirect = q["redirect_uri"]
        state = q.get("state", "")
        if q.get("prompt") == "none" and os.environ.get("FAKE_ENTRA_NO_SESSION"):
            self.redirect(
                redirect
                + "?"
                + urllib.parse.urlencode(
                    {
                        "error": "login_required",
                        "error_description": "AADSTS50058: silent sign-in failed",
                        "state": state,
                    }
                )
            )
            return
        code = secrets.token_urlsafe(24)
        CODES[code] = {
            "challenge": q.get("code_challenge", ""),
            "method": q.get("code_challenge_method", ""),
            "redirect_uri": redirect,
            "scope": q.get("scope", ""),
            "client_id": q.get("client_id", ""),
            "login_hint": q.get("login_hint", ""),
        }
        self.redirect(redirect + "?" + urllib.parse.urlencode({"code": code, "state": state}))


class Token(web.RequestHandler):
    def fail(self, error, desc, status=400):
        self.set_status(status)
        self.write({"error": error, "error_description": desc})

    def tokens(self, scope: str, client_id: str, with_id: bool) -> dict:
        api = [s for s in scope.split() if s.startswith("api://")]
        aud = api[0].rsplit("/", 1)[0] if api else "none"
        graph_scopes = [s for s in scope.split() if not api and s not in OIDC]
        user = GRAPH.get("user", USER) if graph_scopes else USER
        now = int(time.time())
        rt = "rt-" + secrets.token_urlsafe(16)
        REFRESH[rt] = {"client_id": client_id, "user": user}
        out = {
            "token_type": "Bearer",
            "scope": scope,
            "expires_in": 3600,
            "access_token": jwt(
                {
                    "aud": aud,
                    "iss": "fake-entra",
                    "iat": now,
                    "exp": now + 3600,
                    "scp": "access_as_user",
                    "preferred_username": USER,
                    "oid": "oid-" + USER,
                    "azp": client_id,
                }
            ),
            "refresh_token": rt,
        }
        if graph_scopes:
            out["access_token"] = jwt(
                {
                    "aud": "https://graph.microsoft.com",
                    "iss": "fake-entra",
                    "uti": secrets.token_urlsafe(8),
                    "iat": now,
                    "exp": now + 3600,
                    "scp": GRAPH.get(
                        "scp", " ".join([*graph_scopes, "openid", "profile", "email"])
                    ),
                    "upn": user,
                    "tid": "tenant",
                    "oid": "oid-" + user,
                    "appid": client_id,
                    **({"roles": GRAPH["roles"]} if GRAPH.get("roles") else {}),
                }
            )
        if with_id:
            out["id_token"] = jwt(
                {
                    "aud": client_id,
                    "preferred_username": user,
                    "name": "J. Doe",
                    "oid": "oid-" + user,
                    "tid": "tenant",
                    "iat": now,
                    "exp": now + 3600,
                }
            )
        return out

    def post(self, tenant):
        g = self.get_body_argument
        grant = g("grant_type", "")
        client_id = g("client_id", "")
        if grant == "authorization_code":
            entry = CODES.pop(g("code", ""), None)
            if entry is None:
                return self.fail("invalid_grant", "AADSTS70000: unknown or used code")
            if entry["redirect_uri"] != g("redirect_uri", ""):
                return self.fail("invalid_grant", "redirect_uri mismatch")
            if entry["method"] == "S256":
                expected = b64(hashlib.sha256(g("code_verifier", "").encode()).digest())
                if expected != entry["challenge"]:
                    return self.fail("invalid_grant", "AADSTS501481: code_verifier mismatch")
            scope = g("scope", entry["scope"])
            if "Mail.Read" in scope:
                COUNTS["graph_codes"] += 1
            return self.write(self.tokens(scope, client_id, with_id=True))
        if grant == "refresh_token":
            entry = REFRESH.pop(g("refresh_token", ""), None)
            if entry is None:
                return self.fail("invalid_grant", "AADSTS700082: refresh token expired or revoked")
            if "Mail.Read" in g("scope", ""):
                COUNTS["graph_refreshes"] += 1
            return self.write(self.tokens(g("scope", ""), client_id, with_id=False))
        return self.fail("unsupported_grant_type", grant)


class UsageMe(web.RequestHandler):
    def get(self):
        auth = self.request.headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ")
        try:
            claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
        except (IndexError, ValueError):
            claims = {}
        if not auth.startswith("Bearer ") or claims.get("aud") != "api://gateway":
            self.set_status(401)
            return self.write({"error": {"code": "unauthorized"}})
        COUNTS["usage_calls"] += 1
        self.write(
            {
                "tier": "standard",
                "caller": claims.get("preferred_username"),
                "day": {
                    "limit": 5000000,
                    "used": 1250000,
                    "quota_used": 1250000,
                    "resets": "2026-12-28T05:00:00Z",
                },
                "month": {
                    "limit": 100000000,
                    "used": None,
                    "quota_used": None,
                    "resets": "2027-01-01T05:00:00Z",
                },
                "cost": {"currency": "USD", "day": 64.23, "month": 3459.55},
                "note": "Made-up figures from the fake gateway",
                "as_of": "2026-12-27T15:00:00Z",
            }
        )


class TestControl(web.RequestHandler):
    def get(self):
        self.write(COUNTS)

    def post(self):
        GRAPH.clear()
        GRAPH.update(json.loads(self.request.body or b"{}"))
        self.write({"ok": True})


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8600)
    args = p.parse_args()
    app = web.Application(
        [
            (r"/([^/]+)/oauth2/v2.0/authorize", Authorize),
            (r"/([^/]+)/oauth2/v2.0/token", Token),
            (r"/_test/(?:state|graph)", TestControl),
            (r"/usage/me", UsageMe),
        ]
    )
    app.listen(args.port, address="127.0.0.1")
    sys.stderr.write(f"fake_entra: listening on 127.0.0.1:{args.port} as {USER}\n")
    asyncio.get_event_loop().run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
