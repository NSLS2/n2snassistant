#!/usr/bin/env python
"""A fake GitHub for local tests: the endpoints of a GitHub App's user token
flow that the router uses, with GitHub's own quirks (a refused token request is
a 200 with an error in the body, and every refresh replaces the refresh token).

    GET    /login/oauth/authorize              redirects straight back with a code
    POST   /login/oauth/access_token           code + PKCE verifier + client secret, or
                                               a refresh token + client secret
    GET    /api/user                           the login for a live access token
    DELETE /api/applications/<id>/token        revoke (client id and secret as basic auth)
    GET    /_test/state                        what the tests assert on

The first access token expires in 1200 s (under the holder's 1800 s margin, so
the holder refreshes it at once); later ones in 28800 s.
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

CLIENT_ID = "fake-gh-client"
SECRET = "fake-gh-secret"
LOGIN = "octocat"
CODES: dict[str, dict] = {}
REFRESH: set[str] = set()
ACCESS: set[str] = set()
STATE = {"exchanges": 0, "refreshes": 0, "revoked": [], "refused": [], "issued": []}


def b64(d: bytes) -> str:
    return base64.urlsafe_b64encode(d).rstrip(b"=").decode()


class Authorize(web.RequestHandler):
    def get(self):
        q = {k: self.get_argument(k, "") for k in self.request.arguments}
        if q.get("client_id") != CLIENT_ID:
            raise web.HTTPError(400, "bad client_id")
        code = secrets.token_urlsafe(16)
        CODES[code] = {"challenge": q.get("code_challenge", ""), "redirect_uri": q["redirect_uri"]}
        self.redirect(
            q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": code, "state": q["state"]})
        )


class Token(web.RequestHandler):
    def refuse(self, error):
        STATE["refused"].append(error)
        self.write({"error": error, "error_description": error})

    def post(self):
        g = self.get_body_argument
        if g("client_id", "") != CLIENT_ID or g("client_secret", "") != SECRET:
            return self.refuse("incorrect_client_credentials")
        if g("grant_type", "") == "refresh_token":
            if g("refresh_token", "") not in REFRESH:
                return self.refuse("bad_refresh_token")
            REFRESH.discard(g("refresh_token"))
            STATE["refreshes"] += 1
            expires = 28800
        else:
            entry = CODES.pop(g("code", ""), None)
            if entry is None:
                return self.refuse("bad_verification_code")
            if entry["redirect_uri"] != g("redirect_uri", ""):
                return self.refuse("redirect_uri_mismatch")
            if b64(hashlib.sha256(g("code_verifier", "").encode()).digest()) != entry["challenge"]:
                return self.refuse("bad_verification_code")
            STATE["exchanges"] += 1
            expires = 1200
        access, refresh = "ghu_" + secrets.token_hex(16), "ghr_" + secrets.token_hex(16)
        ACCESS.add(access)
        STATE["issued"].append(access)
        REFRESH.add(refresh)
        self.write(
            {
                "access_token": access,
                "expires_in": expires,
                "refresh_token": refresh,
                "refresh_token_expires_in": 15897600,
                "scope": "",
                "token_type": "bearer",
            }
        )


class User(web.RequestHandler):
    def get(self):
        token = self.request.headers.get("Authorization", "").removeprefix("Bearer ")
        if token not in ACCESS:
            raise web.HTTPError(401)
        self.write({"login": LOGIN})


class Revoke(web.RequestHandler):
    def delete(self, client_id):
        auth = self.request.headers.get("Authorization", "").removeprefix("Basic ")
        if base64.b64decode(auth or "Og==").decode() != f"{CLIENT_ID}:{SECRET}":
            raise web.HTTPError(401)
        token = json.loads(self.request.body)["access_token"]
        if token not in ACCESS:
            raise web.HTTPError(404)
        ACCESS.discard(token)
        STATE["revoked"].append(token)
        self.set_status(204)


class TestState(web.RequestHandler):
    def get(self):
        self.write({**STATE, "live_access": len(ACCESS), "live_refresh": len(REFRESH)})


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8610)
    args = p.parse_args()
    app = web.Application(
        [
            (r"/login/oauth/authorize", Authorize),
            (r"/login/oauth/access_token", Token),
            (r"/api/user", User),
            (r"/api/applications/([^/]+)/token", Revoke),
            (r"/_test/state", TestState),
        ]
    )
    app.listen(args.port, address="127.0.0.1")
    sys.stderr.write(f"fake_github: listening on 127.0.0.1:{args.port}\n")
    asyncio.get_event_loop().run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
