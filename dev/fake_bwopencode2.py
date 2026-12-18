#!/usr/bin/env python
"""A stand-in for `bwopencode2 --serve-headless --serve-port PORT --n2c-token all`.

It behaves like the OpenCode 2 web server as far as the proxy and the router
care: listens on the user's publish address (127.H1.H2.1, like the sandbox),
`/` answers without credentials (as does `/global/health`, which on the real
server is just the web UI's page, not a health API), `/api/*` needs Basic auth
`opencode:$BWOPENCODE2_SERVE_PASSWORD`, `/api/event` is a server-sent event
stream, `/ws` is a WebSocket echo, and `/_assets/app.js` is a page asset
fetched from an absolute path (the reason the router exists). `/api/env`
reports what the launcher would have mounted: N2SN_CREDS_DIR and whether the
AIFAPIM_TOKEN_FILE exists, so a test can check the token plumbing end to end.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys

from tornado import web, websocket

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from n2snassistant.publish import publish_address  # noqa: E402

PASSWORD = os.environ.get("BWOPENCODE2_SERVE_PASSWORD", "")
EVENTS = []


def authorized(handler: web.RequestHandler) -> bool:
    header = handler.request.headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return False
    try:
        user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
    except ValueError:
        return False
    return user == "opencode" and pw == PASSWORD


class Open(web.RequestHandler):
    def get(self):
        self.set_header("Content-Type", "text/html; charset=utf-8")
        self.write(
            "<!doctype html><title>fake opencode</title>"
            '<script src="/_assets/app.js"></script>'
            "<p>fake opencode web ui</p>"
        )


class Health(web.RequestHandler):
    # Like the real server: not an API, the SPA page. Checked on OpenCode 2.x
    # (2026-12-04).
    def get(self):
        self.set_header("Content-Type", "text/html; charset=utf-8")
        self.write("<!doctype html><title>OpenCode</title><p>fake opencode web ui</p>")


class Asset(web.RequestHandler):
    def get(self):
        self.set_header("Content-Type", "application/javascript")
        self.set_header("Cache-Control", "no-cache")
        self.write("window.fakeOpencode = true;\n")


class SlowAsset(web.RequestHandler):
    """Stays open for a second, as a page load's many files do together."""

    async def get(self):
        await asyncio.sleep(1)
        self.set_header("Content-Type", "application/javascript")
        self.write("window.fakeOpencode = true;\n")


class ServiceWorker(web.RequestHandler):
    """OpenCode's own worker, which caches the app; the router must not pass it on."""

    def get(self):
        self.set_header("Content-Type", "application/javascript")
        self.write("// fake opencode service worker\n")


class Icons(web.RequestHandler):
    """OpenCode's own icons and manifest; the router must answer these itself."""

    def get(self, *args):
        self.set_header("Content-Type", "text/plain")
        self.write("fake opencode icon\n")


class Api(web.RequestHandler):
    def prepare(self):
        if not authorized(self):
            self.set_header("WWW-Authenticate", 'Basic realm="opencode"')
            raise web.HTTPError(401)


class Info(Api):
    def get(self):
        # Like OpenCode 2's /api/info, which has the version (2.5.1).
        self.write(
            {
                "name": "fake-opencode",
                "version": "0.0.0-fake",
                "port": self.application.settings["port"],
            }
        )


class Env(Api):
    def get(self):
        token_file = os.environ.get("AIFAPIM_TOKEN_FILE", "")
        self.write(
            {
                "cwd": os.getcwd(),
                "N2SN_CREDS_DIR": os.environ.get("N2SN_CREDS_DIR", ""),
                "AIFAPIM_TOKEN_FILE": token_file,
                "token_present": bool(token_file) and os.path.exists(token_file),
                "argv": sys.argv[1:],
            }
        )


class Echo(Api):
    def post(self):
        self.write({"echo": self.request.body.decode("utf-8", "replace")})


class Events(Api):
    async def get(self):
        self.set_header("Content-Type", "text/event-stream")
        self.set_header("Cache-Control", "no-cache")
        for i in range(3):
            self.write(f"data: {json.dumps({'tick': i})}\n\n")
            await self.flush()
            await asyncio.sleep(0.2)
        self.finish()


class WS(websocket.WebSocketHandler):
    def check_origin(self, origin):
        return True

    def open(self):
        if not authorized(self):
            self.close(code=4401, reason="unauthorized")

    def on_message(self, message):
        self.write_message(f"echo:{message}")


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--serve-headless", action="store_true")
    p.add_argument("--serve-port", type=int, required=True)
    p.add_argument("--n2c-token", action="append", default=[])
    p.add_argument("--bwprofile")
    args = p.parse_args()
    if len(PASSWORD) < 12:
        sys.stderr.write("fake_bwopencode2: BWOPENCODE2_SERVE_PASSWORD must have 12+ chars\n")
        return 1
    address = publish_address()
    app = web.Application(
        [
            (r"/", Open),
            (r"/global/health", Health),
            (r"/_assets/app.js", Asset),
            (r"/_assets/slow-\d+\.js", SlowAsset),
            (r"/sw.js", ServiceWorker),
            (r"/icons/prod/(.*)", Icons),
            (r"/favicon.ico", Icons),
            (r"/site.webmanifest", Icons),
            (r"/api/info", Info),
            (r"/api/env", Env),
            (r"/api/echo", Echo),
            (r"/api/event", Events),
            (r"/ws", WS),
        ],
        port=args.serve_port,
    )
    app.listen(args.serve_port, address=address)
    sys.stderr.write(f"fake_bwopencode2: listening on {address}:{args.serve_port}\n")
    asyncio.get_event_loop().run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
