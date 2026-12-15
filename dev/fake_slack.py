#!/usr/bin/env python
"""A fake Slack for local tests: the endpoints of a rotating, PKCE user-token
sign-in that the router uses, with Slack's own quirks (every answer is 200 with
`ok`, a refresh token works once, the user token is under `authed_user` for the
first exchange and at the top level for a refresh).

    GET  /oauth/v2/authorize         redirects straight back with a code
    POST /api/oauth.v2.access        code + PKCE verifier, or a refresh token; the
                                     client secret as HTTP Basic when there is one
    POST /api/auth.test              the user and organization of a live access token
    POST /api/auth.revoke            revoke a live access token
    GET  /_test/state                what the tests assert on

The token is organization-wide by default (`is_enterprise_install: true`, no
`team`, `enterprise.id`), as Slack answers for an org-level install. The first
access token lives 1200 s (under the holder's 1800 s margin, so the holder
refreshes it at once); later ones 43200 s. CONFIG changes the behaviour for a
test: a token for a single workspace (`org` false), another organization,
rotation off, a client secret required, or a refresh whose answer is lost (the
connection is closed after the token is used up).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import secrets
import sys
import urllib.parse

from tornado import web

CLIENT_ID = "fake-slack-client"
SECRET = "fake-slack-secret"
TEAM_ID = "TFAKE"
ENTERPRISE_ID = "EFAKE"
CONFIG: dict = {}
CODES: dict[str, dict] = {}
REFRESH: set[str] = set()
ACCESS: set[str] = set()
STATE: dict = {}


def reset(**config) -> None:
    CONFIG.clear()
    CONFIG.update(
        {
            "org": True,
            "enterprise": ENTERPRISE_ID,
            "rotation": True,
            "need_secret": False,
            "drop_refresh": False,
        }
    )
    CONFIG.update(config)
    CODES.clear()
    REFRESH.clear()
    ACCESS.clear()
    STATE.clear()
    STATE.update(
        {
            "exchanges": 0,
            "refresh_requests": 0,
            "refreshes": 0,
            "revoked": [],
            "refused": [],
            "authorize_teams": [],
            "issued": [],
        }
    )


reset()


def b64(d: bytes) -> str:
    return base64.urlsafe_b64encode(d).rstrip(b"=").decode()


class Authorize(web.RequestHandler):
    def get(self):
        q = {k: self.get_argument(k, "") for k in self.request.arguments}
        if q.get("client_id") != CLIENT_ID or not q.get("user_scope"):
            raise web.HTTPError(400, "bad client_id or no user_scope")
        STATE["authorize_teams"].append(q.get("team", ""))
        code = secrets.token_urlsafe(16)
        CODES[code] = {
            "challenge": q.get("code_challenge", ""),
            "redirect_uri": q["redirect_uri"],
            "scope": q["user_scope"],
        }
        self.redirect(
            q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": code, "state": q["state"]})
        )


class Api(web.RequestHandler):
    def answer(self, data: dict):
        self.set_header("Content-Type", "application/json")
        self.finish(json.dumps(data))

    def refuse(self, error: str):
        STATE["refused"].append(error)
        self.answer({"ok": False, "error": error})

    def bearer(self) -> str:
        return self.request.headers.get("Authorization", "").removeprefix("Bearer ")


class Access(Api):
    def post(self):
        g = self.get_body_argument
        basic = self.request.headers.get("Authorization", "").removeprefix("Basic ")
        has_secret = bool(basic) and base64.b64decode(basic).decode() == f"{CLIENT_ID}:{SECRET}"
        client_id = g("client_id", "") or (
            base64.b64decode(basic).decode().split(":")[0] if basic else ""
        )
        if client_id != CLIENT_ID:
            return self.refuse("invalid_client_id")
        if CONFIG["need_secret"] and not has_secret:
            return self.refuse("bad_client_secret")
        if g("grant_type", "") == "refresh_token":
            STATE["refresh_requests"] += 1
            if g("refresh_token", "") not in REFRESH:
                return self.refuse("invalid_refresh_token")
            REFRESH.discard(g("refresh_token"))
            if CONFIG["drop_refresh"]:
                # The token is used up and the answer never arrives.
                return self.request.connection.close()
            STATE["refreshes"] += 1
            expires, first = 43200, False
        else:
            entry = CODES.pop(g("code", ""), None)
            if entry is None:
                return self.refuse("invalid_code")
            if entry["redirect_uri"] != g("redirect_uri", ""):
                return self.refuse("bad_redirect_uri")
            if b64(hashlib.sha256(g("code_verifier", "").encode()).digest()) != entry["challenge"]:
                return self.refuse("bad_code_verifier")
            STATE["exchanges"] += 1
            expires, first = 1200, True
        access = "xoxe.xoxp-1-" + secrets.token_hex(24)
        refresh = "xoxe-1-" + secrets.token_hex(24)
        ACCESS.add(access)
        STATE["issued"].append(access)
        token = {"access_token": access, "token_type": "user", "scope": "channels:read"}
        if CONFIG["rotation"]:
            REFRESH.add(refresh)
            token.update({"refresh_token": refresh, "expires_in": expires})
        out = {
            "ok": True,
            "team": None if CONFIG["org"] else {"id": TEAM_ID, "name": "fake-team"},
            "enterprise": {"id": CONFIG["enterprise"], "name": "fake-org"},
            "is_enterprise_install": CONFIG["org"],
        }
        out.update({"authed_user": {"id": "U1", **token}} if first else token)
        self.answer(out)


class AuthTest(Api):
    def post(self):
        if self.bearer() not in ACCESS:
            return self.refuse("invalid_auth")
        # auth_test_busy=N: the next N calls answer as a Slack in trouble;
        # auth_test_empty=N: the next N calls answer an empty 200.
        if CONFIG.get("auth_test_busy", 0) > 0:
            CONFIG["auth_test_busy"] -= 1
            return self.refuse("service_unavailable")
        if CONFIG.get("auth_test_empty", 0) > 0:
            CONFIG["auth_test_empty"] -= 1
            return self.finish(b"")
        self.answer(
            {
                "ok": True,
                "user": "fake.user",
                "user_id": "U1",
                # As Slack answers an org-wide token on dev: the organization's name and ID.
                "team": "fake-org" if CONFIG["org"] else "fake-team",
                "team_id": CONFIG["enterprise"] if CONFIG["org"] else TEAM_ID,
                "enterprise_id": CONFIG["enterprise"],
                "is_enterprise_install": CONFIG["org"],
            }
        )


class AuthRevoke(Api):
    def post(self):
        token = self.bearer()
        if token not in ACCESS:
            return self.refuse("invalid_auth")
        ACCESS.discard(token)
        STATE["revoked"].append(token)
        self.answer({"ok": True, "revoked": True})


class TestState(web.RequestHandler):
    def get(self):
        self.write({**STATE, "live_access": len(ACCESS), "live_refresh": len(REFRESH)})


def make_app() -> web.Application:
    return web.Application(
        [
            (r"/oauth/v2/authorize", Authorize),
            (r"/api/oauth.v2.access", Access),
            (r"/api/auth.test", AuthTest),
            (r"/api/auth.revoke", AuthRevoke),
            (r"/_test/state", TestState),
        ]
    )


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8620)
    p.add_argument(
        "--need-secret",
        action="store_true",
        help="refuse a request without the client secret (Slack does for a refresh)",
    )
    args = p.parse_args()
    reset(need_secret=args.need_secret)
    make_app().listen(args.port, address="127.0.0.1")
    sys.stderr.write(f"fake_slack: listening on 127.0.0.1:{args.port}\n")
    asyncio.get_event_loop().run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
