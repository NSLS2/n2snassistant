#!/usr/bin/env python
"""A fake Atlassian OAuth 2.0 (3LO) server for local tests: the endpoints the router
uses, with Atlassian's own quirks (JSON bodies, no PKCE, a client secret on every token
request, rotating refresh tokens, and a refused refresh is a 403 `invalid_grant`).

    GET  /authorize        redirects straight back with a code
    POST /oauth/token      code + client secret, or a refresh token + client secret
    GET  /oauth/token/accessible-resources   the sites a live access token reaches
    GET  /ex/jira/<id>/rest/api/2/myself    the user the token is for
    GET  /_test/state      what the tests assert on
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

CLIENT_ID = "fake-jira-client"
SECRET = "fake-jira-secret"
EMAIL = "jdoe@example.org"
CLOUD_ID = "00000000-0000-0000-0000-000000000000"
CODES: dict[str, dict] = {}
REFRESH: set[str] = set()
ACCESS: set[str] = set()
STATE: dict = {}


def reset(offline_access: bool = True) -> None:
    CODES.clear()
    REFRESH.clear()
    ACCESS.clear()
    STATE.clear()
    STATE.update(
        {
            "exchanges": 0,
            "refreshes": 0,
            "offline_access": offline_access,
            "no_sites": False,
            "queries": [],
        }
    )


reset()


class Authorize(web.RequestHandler):
    def get(self):
        q = {k: self.get_argument(k, "") for k in self.request.arguments}
        if q.get("client_id") != CLIENT_ID:
            raise web.HTTPError(400, "bad client_id")
        STATE["queries"].append(q)
        code = secrets.token_urlsafe(16)
        CODES[code] = {"redirect_uri": q["redirect_uri"], "challenge": q.get("code_challenge", "")}
        self.redirect(
            q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": code, "state": q["state"]})
        )


class Token(web.RequestHandler):
    def refuse(self, status, error):
        self.set_status(status)
        self.write({"error": error, "error_description": error})

    def post(self):
        g = json.loads(self.request.body)
        if g.get("client_id") != CLIENT_ID or g.get("client_secret") != SECRET:
            return self.refuse(401, "access_denied")
        if g.get("grant_type") == "refresh_token":
            if g.get("refresh_token") not in REFRESH:
                return self.refuse(403, "invalid_grant")
            REFRESH.discard(g["refresh_token"])
            STATE["refreshes"] += 1
        else:
            entry = CODES.pop(g.get("code", ""), None)
            if entry is None or entry["redirect_uri"] != g.get("redirect_uri"):
                return self.refuse(403, "invalid_grant")
            # A code bound to a PKCE challenge needs the matching verifier.
            if entry.get("challenge"):
                digest = hashlib.sha256(g.get("code_verifier", "").encode()).digest()
                if base64.urlsafe_b64encode(digest).rstrip(b"=").decode() != entry["challenge"]:
                    return self.refuse(400, "invalid_request")
            STATE["exchanges"] += 1
        access = "jira-access-" + secrets.token_hex(8)
        ACCESS.add(access)
        out = {"access_token": access, "expires_in": 3600, "scope": "read:jira-work"}
        if STATE["offline_access"]:
            refresh = "jira-refresh-" + secrets.token_hex(8)
            REFRESH.add(refresh)
            out["refresh_token"] = refresh
        self.write(out)


def live(handler):
    token = handler.request.headers.get("Authorization", "").removeprefix("Bearer ")
    if token not in ACCESS:
        raise web.HTTPError(401)


class Sites(web.RequestHandler):
    def get(self):
        live(self)
        sites = [] if STATE["no_sites"] else [{"id": CLOUD_ID, "scopes": ["read:jira-user"]}]
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(sites))


class Myself(web.RequestHandler):
    def get(self, cloud_id):
        live(self)
        if cloud_id != CLOUD_ID:
            raise web.HTTPError(404)
        self.write({"accountId": "112233", "displayName": "J. Doe", "emailAddress": EMAIL})


class TestState(web.RequestHandler):
    def get(self):
        self.write({**STATE, "live_access": len(ACCESS), "live_refresh": len(REFRESH)})


def make_app() -> web.Application:
    return web.Application(
        [
            (r"/authorize", Authorize),
            (r"/oauth/token", Token),
            (r"/oauth/token/accessible-resources", Sites),
            (r"/ex/jira/([^/]+)/rest/api/2/myself", Myself),
            (r"/_test/state", TestState),
        ]
    )


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8612)
    args = p.parse_args()
    make_app().listen(args.port, address="127.0.0.1")
    sys.stderr.write(f"fake_jira: listening on 127.0.0.1:{args.port}\n")
    asyncio.get_event_loop().run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
