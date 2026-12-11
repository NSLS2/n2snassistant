"""The assistant's own icons, for the whole UI. OpenCode's web UI asks for its
icons and its web app manifest at fixed paths (`/icons/prod/...`,
`/site.webmanifest`); the router answers those itself, before anything is
passed on, so the tab, the bookmark and an installed web app show the NSLS-II
Assistant. No sign-in is needed: browsers often fetch icons without cookies,
and the files are public artwork (the NSLS-II turtle with a prompt mark, from
the nsls2-artwork skill)."""

from __future__ import annotations

import re
from functools import cache
from importlib import resources

from tornado import web

from .logs import PathOnlyLogs

CONTENT_TYPES = {
    "favicon.ico": "image/x-icon",
    "favicon-96x96.png": "image/png",
    "favicon.svg": "image/svg+xml",
    "apple-touch-icon.png": "image/png",
    "web-app-manifest-192x192.png": "image/png",
    "web-app-manifest-512x512.png": "image/png",
    "site.webmanifest": "application/manifest+json",
}


@cache
def read(name: str) -> bytes:
    return (resources.files("n2snassistant.router") / "static" / name).read_bytes()


class Icon(PathOnlyLogs, web.RequestHandler):
    def initialize(self, name: str):
        self.name = name

    def get(self):
        self.set_header("Content-Type", CONTENT_TYPES[self.name])
        # A day, so a changed icon reaches browsers soon.
        self.set_header("Cache-Control", "public, max-age=86400")
        self.finish(read(self.name))

    head = get


def _paths(name: str) -> list[str]:
    if name == "site.webmanifest":
        return ["/site.webmanifest"]
    paths = [f"/icons/prod/{name}"]
    return [*paths, "/favicon.ico"] if name == "favicon.ico" else paths


ICON_ROUTES = [
    (re.escape(path), Icon, {"name": name}) for name in CONTENT_TYPES for path in _paths(name)
]
