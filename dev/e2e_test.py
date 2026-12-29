#!/usr/bin/env python
"""Drives the local harness like a browser would (dev/run_e2e.sh starts the
pieces). Exit status 0 when every step passes."""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import json
import os
import pathlib
import re
import sys
import time
import urllib.parse

import requests
from tornado.httpclient import HTTPRequest
from tornado.websocket import websocket_connect

from n2snassistant import __version__

ROUTER = "http://127.0.0.1:8700"
# The web UI's host name (the same router, another Host); each user's web UI
# is on a host name of their own below it, UI, learnt from Open.
UI_HOST = "http://localhost:8700"
UI = None
OPEN = ROUTER + "/_assistant/open"
# E2E_SUBDOMAIN=1: the Hub routes each user's server by a host name of its own
# below the Hub's (dev/jupyterhub_config.py).
SUBDOMAIN = os.environ.get("E2E_SUBDOMAIN") == "1"
HUB = "http://hub.localhost:18000" if SUBDOMAIN else "http://127.0.0.1:18000"
GITHUB = "http://127.0.0.1:8610"
SLACK = "http://127.0.0.1:8620"
ENTRA = "http://127.0.0.1:8600"
PAGE = "/_assistant/connections"
RUN = pathlib.Path("dev/.run/e2e")
USER = "jdoe"
HUB_PASSWORD = os.environ["E2E_HUB_PASSWORD"]
failures = []


def without_scripts(html):
    """The page without its scripts, whose text names things the page does not show."""
    return re.sub(r"<script>.*?</script>", "", html, flags=re.S)


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f": {detail}"))
    if not cond:
        failures.append(name)


def open_leg(session, url=None):
    """Open, as a browser follows it, up to the router's answer to the bound
    Open (a ticket for the web UI, a sign-in, a starting page): Open sends the
    browser to the web UI's host name for a nonce, which comes back with its hash."""
    r = session.get(url or OPEN, allow_redirects=False)
    if not r.headers.get("Location", "").startswith(UI + "/_assistant/enter?next="):
        return r
    r = session.get(r.headers["Location"], allow_redirects=False)
    return session.get(r.headers["Location"], allow_redirects=False)


def wait_for(url, seconds=60):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            if requests.get(url, timeout=2).status_code < 500:
                return True
        except requests.RequestException:
            pass
        time.sleep(0.5)
    return False


def gh_state() -> dict:
    return requests.get(GITHUB + "/_test/state", timeout=5).json()


def slack_state() -> dict:
    return requests.get(SLACK + "/_test/state", timeout=5).json()


def entra_state() -> dict:
    return requests.get(ENTRA + "/_test/state", timeout=5).json()


def graph_fake(**changes):
    """Change what the fake Entra puts in the Microsoft 365 tokens; no arguments resets it."""
    requests.post(ENTRA + "/_test/graph", json=changes, timeout=5)


def claims_of(token: str) -> dict:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def hub_login(session, url, user, password=None):
    """Visit a router URL and sign in at the Hub as `user` (dummy authenticator)."""
    r = session.get(url, allow_redirects=True)
    xsrf = [c.value for c in session.cookies if c.name == "_xsrf" and c.path == "/hub/"][-1]
    next_url = urllib.parse.parse_qs(urllib.parse.urlparse(r.url).query).get("next", [""])[0]
    return session.post(
        HUB + "/hub/login",
        params={"next": next_url},
        data={"username": user, "password": password or HUB_PASSWORD, "_xsrf": xsrf},
        allow_redirects=True,
    )


def main() -> int:
    global UI
    check("hub up", wait_for(HUB + "/hub/api"))
    check("router up", wait_for(ROUTER + "/_assistant/health"))
    r = requests.get(ROUTER + "/_assistant/health", timeout=10)
    check(
        "the health check names the version",
        r.json() == {"status": "ok", "version": __version__},
        r.text,
    )
    check(
        "health on the web UI's host name too",
        requests.get(UI_HOST + "/_assistant/health", timeout=10).status_code == 200,
    )

    for name in (USER, "e2eadmin"):
        other = requests.Session()
        r = hub_login(other, ROUTER + "/_assistant/signin", name, password="any-password")
        check(
            f"the test Hub refuses {name} without this run's password",
            "/hub/login" in r.url and r.status_code == 403,
            f"{r.status_code} {r.url}",
        )

    s = requests.Session()
    s.headers["Sec-Fetch-Mode"] = "navigate"
    s.headers["Accept"] = "text/html"

    # 0. Not signed in: / is a public landing page in the site's template, with
    # its files served without sign-in.
    r = s.get(ROUTER + "/", allow_redirects=False)
    check(
        "signed out: public landing page in the site template",
        r.status_code == 200
        and "E2E site" in r.text
        and "/_assistant/signin" in r.text
        and "OpenCode, an AI coding assistant, in your browser." in r.text
        and "GitHub" not in r.text,
        f"{r.status_code} {r.text[:200]}",
    )
    r = s.get(ROUTER + "/_assistant/static/site.css", allow_redirects=False)
    check("static file without sign-in", r.status_code == 200 and "e2e site css" in r.text)
    r = s.get(ROUTER + "/_assistant/static/%2e%2e/health", allow_redirects=False)
    check("static does not climb out", r.status_code in (403, 404), r.status_code)
    r = s.get(ROUTER + "/_assistant/hub", allow_redirects=False)
    check(
        "hub link goes to the Hub home",
        r.status_code == 302 and r.headers["Location"].endswith("/hub/home"),
        r.headers.get("Location"),
    )
    r = s.get(ROUTER + "/", headers={"Sec-Fetch-Mode": "cors"}, allow_redirects=False)
    check("a fetch of / is not the landing page (no sign-in: 403)", r.status_code == 403)

    # An app page asks for the Hub sign-in too, and keeps the scheme asked for.
    nav = {"Sec-Fetch-Mode": "navigate", "Accept": "text/html"}
    r = requests.get(
        ROUTER + "/_assistant/app/connections?scheme=dark",
        headers=nav,
        allow_redirects=False,
        timeout=10,
    )
    check(
        "signed out: an app page goes to the Hub sign-in, with the scheme kept",
        r.status_code == 302
        and "/hub/" in r.headers.get("Location", "")
        and "assistant-scheme=dark" in r.headers.get("Set-Cookie", ""),
        f"{r.status_code} {r.headers}",
    )

    # 1. First visit: Sign in sends the browser to the Hub to sign in.
    r = s.get(ROUTER + "/_assistant/signin", allow_redirects=True)
    check("redirected to hub login", "/hub/login" in r.url, r.url)
    xsrf = [c.value for c in s.cookies if c.name == "_xsrf" and c.path == "/hub/"][-1]
    next_url = urllib.parse.parse_qs(urllib.parse.urlparse(r.url).query).get("next", [""])[0]
    r = s.post(
        HUB + "/hub/login",
        params={"next": next_url},
        data={"username": USER, "password": HUB_PASSWORD, "_xsrf": xsrf},
        allow_redirects=True,
    )
    # 2. Hub OAuth completes (no confirm page), server is stopped: a page load
    # does not start it, the user's own same-origin POST does; then the
    # starting page.
    check(
        "back on router after hub oauth",
        r.url.startswith(ROUTER),
        f"{r.url} {r.status_code} {r.text[:300]!r}",
    )
    check(
        "a page load does not start the server: a Start button instead",
        "OpenCode is stopped" in r.text
        and '<form class="starts" method="post" action="/_assistant/signin">' in r.text,
        r.text[:300],
    )
    start = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "same-origin", "Accept": "text/html"}
    # A browser sends an empty form as application/x-www-form-urlencoded too.
    r = s.post(
        ROUTER + "/_assistant/signin",
        data={"next": ""},
        headers={**start, "Sec-Fetch-Site": "cross-site"},
        allow_redirects=False,
    )
    check("a cross-site Start is refused", r.status_code == 403, r.status_code)
    r = s.post(ROUTER + "/_assistant/signin", data={"next": ""}, headers=start)
    check("starting page", "Starting OpenCode" in without_scripts(r.text), r.text[:300])
    check(
        "the starting page has the icon, the steps and the status line, and nothing moves",
        'class="starting-icon"' in r.text
        and 'id="step-start" class="now" aria-current="step"' in r.text
        and 'id="msg"' in r.text
        and "@keyframes" not in r.text
        and "State:" not in r.text,
        r.text[:300],
    )

    # 3. Wait for the named server.
    deadline = time.time() + 90
    status = {}
    while time.time() < deadline:
        status = s.get(ROUTER + "/_assistant/status", headers={"Sec-Fetch-Mode": "cors"}).json()
        if status.get("server") == "running":
            break
        time.sleep(1)
    check("server oc running", status.get("server") == "running", json.dumps(status))
    if SUBDOMAIN:
        # The mode is really on: the Hub gives the server a host name of its own,
        # which the router must send for every check below to pass.
        hub_xsrf = [c.value for c in s.cookies if c.name == "_xsrf" and c.path == "/hub/"][-1]
        model = s.get(
            HUB + f"/hub/api/users/{USER}",
            headers={"X-XSRFToken": hub_xsrf, "Referer": HUB + "/hub/", "Sec-Fetch-Mode": "cors"},
            timeout=10,
        ).json()
        url = (model.get("servers") or {}).get("oc", {}).get("url", "")
        check(
            "subdomain mode: the server's url is on a host name of its own",
            urllib.parse.urlsplit(url).netloc.endswith(".hub.localhost:18000"),
            url,
        )

    # 4. Next page load: the silent Entra sign-in, then the landing page.
    r = s.get(ROUTER + "/_assistant/signin", allow_redirects=False)
    check(
        "redirect to entra",
        r.status_code == 302 and "/oauth2/v2.0/authorize" in r.headers["Location"],
        r.headers.get("Location"),
    )
    loc = r.headers["Location"]
    q = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
    check("prompt=none on first attempt", q.get("prompt") == ["none"], q)
    check("login_hint", q.get("login_hint") == [f"{USER}@example.org"], q)
    check("pkce", q.get("code_challenge_method") == ["S256"], q)
    r = s.get(loc, allow_redirects=True)
    check(
        "Sign in ends on the landing page with the profile, not in the web UI",
        r.url == ROUTER + "/"
        and "fake opencode web ui" not in r.text
        and '<option value="default" selected>default (~/assistant)</option>' in r.text
        and "Add profiles in ~/.config/n2snassistant.json." in r.text,
        f"{r.url} {r.text[-1500:]}",
    )
    r = s.get(OPEN, allow_redirects=False)
    mine = re.fullmatch(
        r"(http://([a-z2-7]{20})\.localhost:8700)/_assistant/enter\?next=%2F",
        r.headers.get("Location", ""),
    )
    check(
        "Open starts the hand-off on the user's own web UI host name, which does not name them",
        r.status_code == 302 and mine is not None and USER not in mine.group(2),
        r.headers.get("Location"),
    )
    UI = mine.group(1)
    print(f"info the web UI of {USER} is on {UI}")
    r = s.get(r.headers["Location"], allow_redirects=False)
    check(
        "... which sets a nonce there and comes back to Open with its hash",
        r.status_code == 302
        and r.headers["Location"].startswith(OPEN + "?next=%2F&bind=")
        and r.headers["Location"].endswith("&at=" + UI.split("//")[1].split(".")[0])
        and "assistant-ui-nonce" in r.headers.get("Set-Cookie", ""),
        f"{r.headers.get('Location')} {r.headers.get('Set-Cookie')}",
    )
    r = s.get(r.headers["Location"], allow_redirects=False)
    ticket_url = r.headers.get("Location", "")
    check(
        "... and Open hands over with a ticket",
        r.status_code == 302 and ticket_url.startswith(UI + "/_assistant/enter?ticket="),
        ticket_url,
    )
    other = requests.get(ticket_url, allow_redirects=False, timeout=10)
    check(
        "a ticket is refused in a browser that did not ask for it",
        other.status_code == 302
        and other.headers["Location"] == ROUTER + "/"
        and "assistant-ui=" not in other.headers.get("Set-Cookie", ""),
        f"{other.status_code} {other.headers}",
    )
    r = open_leg(s)
    ticket_url = r.headers.get("Location", "")
    r = s.get(ticket_url, allow_redirects=False)
    check(
        "the ticket becomes the web UI host's session cookie, then the web UI",
        r.status_code == 302
        and r.headers.get("Location") == "/"
        and "assistant-ui=" in r.headers.get("Set-Cookie", "")
        and "HttpOnly" in r.headers.get("Set-Cookie", ""),
        f"{r.status_code} {r.headers}",
    )
    r = s.get(ticket_url, allow_redirects=False)
    check(
        "a ticket works once",
        r.status_code == 302 and r.headers["Location"] == ROUTER + "/",
        f"{r.status_code} {r.headers.get('Location')}",
    )
    r = s.get(UI + "/", allow_redirects=False)
    check("the web UI on its own host name", "fake opencode web ui" in r.text, r.text[:200])
    check(
        "... relayed unchanged, with no bar added",
        "n2sn-" not in r.text and "Signed in as" not in r.text,
        r.text[-400:],
    )
    navigate = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
    r = s.get(UI + "/", allow_redirects=False, headers=navigate)
    tag = '<script src="/_assistant/touch-fix.js"></script>'
    check(
        "a page load of the web UI gets the touch-bar script once, before its own",
        r.text.count(tag) == 1 and r.text.index(tag) < r.text.index('<script src="/_assets/'),
        r.text[:300],
    )
    r = requests.get(UI + "/_assistant/touch-fix.js", allow_redirects=False, timeout=30)
    check(
        "the touch-bar script is served on the web UI host without a session",
        r.status_code == 200
        and r.headers["Content-Type"].startswith("application/javascript")
        and "(hover: none) and (pointer: coarse)" in r.text,
        f"{r.status_code} {r.text[:100]}",
    )
    check(
        "the web UI host's session is not a router cookie, and the other way round",
        # The Hub's own cookies in subdomain mode (hub.localhost and below it)
        # never reach the web UI's host name.
        {
            c.name
            for c in s.cookies
            if c.domain.endswith("localhost") and not c.domain.endswith("hub.localhost")
        }
        == {"assistant-ui"}
        and "assistant-ui" not in {c.name for c in s.cookies if c.domain == "127.0.0.1"},
        [(c.name, c.domain) for c in s.cookies],
    )
    # Tornado's signed value: 2|1:0|<len>:<time>|<len>:<name>|<len>:<base64 value>|<sig>
    cookie = next(c.value for c in s.cookies if c.name == "assistant-ui")
    value = base64.b64decode(cookie.split("|")[4].split(":", 1)[1]).decode()
    check(
        "the session cookie holds an id, not the Hub token",
        re.fullmatch(r"[A-Za-z0-9_-]{43}", value) is not None,
        value,
    )
    r = s.get(UI_HOST + "/s/x?y=1", allow_redirects=False, headers={"Accept": "text/html"})
    check(
        "a page load on the bare web UI host name goes through Open",
        r.status_code == 302
        and r.headers["Location"] == OPEN + "?" + urllib.parse.urlencode({"next": "/s/x?y=1"}),
        r.headers.get("Location"),
    )
    for name in ("www", "a" * 19, "x." + "a" * 20):
        r = s.get(f"http://{name}.localhost:8700/", headers={"Accept": "text/html"})
        check(f"{name}.<web UI host> is nobody's", r.status_code == 404, r.status_code)
    other = "http://" + "a" * 20 + ".localhost:8700"
    r = s.get(other + "/api/info", headers={"Sec-Fetch-Mode": "cors", "Accept": "*/*"})
    check("another web UI host name is not this user's", r.status_code == 403, r.status_code)
    r = s.get(ROUTER + "/some/old/link?x=1", allow_redirects=False)
    check(
        "an old link into the web UI on the router's host name goes through Open",
        r.status_code == 302
        and r.headers["Location"]
        == "/_assistant/open?" + urllib.parse.urlencode({"next": "/some/old/link?x=1"}),
        r.headers.get("Location"),
    )
    r = s.get(ROUTER + "/api/info", headers={"Sec-Fetch-Mode": "cors", "Accept": "*/*"})
    check("the router's host name never serves OpenCode", r.status_code == 404, r.status_code)

    status = s.get(ROUTER + "/_assistant/status", headers={"Sec-Fetch-Mode": "cors"}).json()
    check("status signed in", status.get("signed_in") is True, json.dumps(status))
    check(
        "status has tokens",
        set(status.get("tokens") or {}) == {"aifapim", "observability"},
        json.dumps(status),
    )

    # 5. The reasons the router exists: absolute asset paths and the API.
    # What a browser sends for the SPA's own fetch() calls.
    api = {"Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin", "Accept": "*/*"}
    r = s.get(UI + "/_assets/app.js", headers=api)
    check("asset at absolute path", r.ok and "fakeOpencode" in r.text, r.status_code)
    check(
        "an asset may be kept by the browser, with the router's own header",
        r.headers.get("Cache-Control") == "private, max-age=31536000, immutable",
        r.headers.get("Cache-Control"),
    )
    check(
        "... and reused only with the cookie that fetched it, never as a worker script",
        {"cookie", "service-worker"} <= {v.strip().lower() for v in r.headers["Vary"].split(",")},
        r.headers.get("Vary"),
    )
    r = s.get(UI + "/api/info", headers=api)
    check("an API reply is not kept", r.headers.get("Cache-Control") == "no-store")
    # A page load asks for about a hundred files at once.
    many = requests.Session()
    many.cookies.update(s.cookies)
    many.mount("http://", requests.adapters.HTTPAdapter(pool_maxsize=150))
    with concurrent.futures.ThreadPoolExecutor(150) as pool:
        codes = [
            c.status_code
            for c in pool.map(
                lambda n: many.get(f"{UI}/_assets/slow-{n}.js", headers=api), range(150)
            )
        ]
    check("150 assets at once are all served", codes == [200] * 150, str(sorted(set(codes))))
    r = s.get(UI + "/api/info", headers=api)
    check(
        "api with basic auth added upstream",
        r.ok and r.json().get("name") == "fake-opencode",
        r.text[:200],
    )
    r = s.post(UI + "/api/echo", data="hello", headers=api)
    check("api post", r.ok and r.json().get("echo") == "hello", r.text[:200])
    r = s.post(UI + "/api/echo", data="x", headers={**api, "Sec-Fetch-Site": "cross-site"})
    check("cross-site post refused", r.status_code == 403, r.status_code)
    r = s.post(
        UI + "/api/echo", data="x", headers={"Accept": "*/*", "Origin": "https://evil.example"}
    )
    check("foreign-origin post refused", r.status_code == 403, r.status_code)
    for host in (ROUTER, UI):
        r = s.get(host + "/_assistant/slack/callback/capture?code=c&state=s", headers=api)
        check(
            f"a path below a callback is the router's (sandboxed 404), never OpenCode's ({host})",
            r.status_code == 404
            and "fake opencode" not in r.text
            and r.headers.get("Content-Security-Policy", "").startswith("sandbox"),
            f"{r.status_code} {r.headers.get('Content-Security-Policy')}",
        )
    r = s.get(UI + "/api/env", headers=api).json()
    check("token file visible to launcher", r.get("token_present") is True, json.dumps(r))
    check(
        "launcher cwd under home",
        r.get("cwd", "").endswith(f"/home/{USER}/assistant"),
        r.get("cwd"),
    )
    # Server-sent events arrive progressively, asked for as a browser does ("*/*").
    t0 = time.time()
    chunks = []
    with s.get(UI + "/api/event", headers=api, stream=True) as r:
        for line in r.iter_lines():
            if line:
                chunks.append((time.time() - t0, line.decode()))
    check("sse three events", len(chunks) == 3, chunks)
    check(
        "sse streamed (not buffered)",
        len(chunks) == 3 and chunks[2][0] - chunks[0][0] > 0.25,
        chunks,
    )
    # The service worker is the router's own, with no sign-in, so a stale one
    # replaces itself after a restart instead of serving a cached app.
    for who, client, host in (
        ("signed in", s, ROUTER),
        ("signed out", requests, ROUTER),
        ("web UI host", s, UI),
    ):
        r = client.get(host + "/sw.js", timeout=10)
        check(
            f"sw.js is the router's removing worker ({who})",
            r.status_code == 200
            and "unregister" in r.text
            and "fake opencode" not in r.text
            and r.headers.get("Cache-Control") == "no-store",
            (r.status_code, r.headers.get("Cache-Control"), r.text[:60]),
        )
    # OpenCode's icons and manifest are replaced by the router's own, with no sign-in.
    static = pathlib.Path("src/n2snassistant/router/static")
    icons = {
        "/favicon.ico": "favicon.ico",
        "/icons/prod/favicon.ico": "favicon.ico",
        "/icons/prod/favicon-96x96.png": "favicon-96x96.png",
        "/icons/prod/favicon.svg": "favicon.svg",
        "/icons/prod/apple-touch-icon.png": "apple-touch-icon.png",
        "/icons/prod/web-app-manifest-192x192.png": "web-app-manifest-192x192.png",
        "/icons/prod/web-app-manifest-512x512.png": "web-app-manifest-512x512.png",
        "/site.webmanifest": "site.webmanifest",
    }
    for who, client, host in (
        ("signed in", s, ROUTER),
        ("signed out", requests, ROUTER),
        ("web UI host", requests, UI),
    ):
        bad = []
        for path, name in icons.items():
            r = client.get(host + path, timeout=10)
            if (
                r.status_code != 200
                or r.content != (static / name).read_bytes()
                or b"fake opencode" in r.content
                or "max-age" not in r.headers.get("Cache-Control", "")
            ):
                bad.append((path, r.status_code))
        check(f"icons and manifest are the router's own ({who})", not bad, bad)
    manifest = requests.get(ROUTER + "/site.webmanifest", timeout=10)
    check(
        "manifest names the assistant",
        manifest.headers["Content-Type"].startswith("application/manifest+json")
        and manifest.json()["name"] == "NSLS-II Assistant",
        manifest.text[:80],
    )
    # Unauthenticated API request: 403, never forwarded.
    r = requests.get(UI + "/api/info", headers=api, timeout=10)
    check("no cookie -> 403", r.status_code == 403, r.status_code)

    # 6. WebSocket through router, hub proxy, server extension, launcher.
    cookie_header = "; ".join(f"{k}={v}" for k, v in s.cookies.get_dict().items())

    async def ws():
        req = HTTPRequest(
            UI.replace("http", "ws") + "/ws",
            headers={"Cookie": cookie_header, "Origin": UI},
        )
        conn = await websocket_connect(req)
        await conn.write_message("ping")
        msg = await asyncio.wait_for(conn.read_message(), 10)
        conn.close()
        return msg

    try:
        msg = asyncio.run(ws())
    except Exception as e:  # noqa: BLE001
        msg = f"error: {e}"
    check("websocket echo", msg == "echo:ping", msg)

    async def ws_bad_path():
        req = HTTPRequest(
            UI.replace("http", "ws") + "/a%2F..%2Fb",
            headers={"Cookie": cookie_header, "Origin": UI},
        )
        try:
            await websocket_connect(req)
        except Exception as e:  # noqa: BLE001
            return str(e)
        return "connected"

    msg = asyncio.run(ws_bad_path())
    check(
        "a WebSocket to a path out of /opencode/ is refused before the upgrade", "400" in msg, msg
    )

    # 7. A second page load does not sign in again (cached, and already signed in).
    r = open_leg(s)
    check(
        "no second entra redirect",
        r.status_code == 302 and r.headers["Location"].startswith(UI + "/_assistant/enter?ticket="),
        f"{r.status_code} {r.headers.get('Location')}",
    )
    r = s.get(ROUTER + "/", allow_redirects=False)
    check(
        "signed in: the landing page, not OpenCode",
        r.status_code == 200
        and "Open the assistant" in r.text
        and "Running" in r.text
        and f"Signed in as {USER}@" in r.text.replace("Signed in as <", "Signed in as ")
        and "fake opencode" not in r.text,
        r.text[:400],
    )
    check(
        "... with the Server and JupyterHub buttons",
        'href="/_assistant/server">Server</a>' in r.text
        and '<a class="button " href="/_assistant/hub">JupyterHub</a>' in r.text
        and "<small><a" not in r.text,
        r.text[-800:],
    )
    r = s.get(ROUTER + "/", headers={"Sec-Fetch-Mode": "cors"}, allow_redirects=False)
    check("a fetch of the router's / is not OpenCode", r.status_code == 404, r.status_code)
    r = s.get(UI + "/", headers={"Sec-Fetch-Mode": "cors"}, allow_redirects=False)
    check("a fetch of the web UI's / reaches OpenCode", "fake opencode" in r.text, r.text[:100])

    # 7a. A frame inside OpenCode's page (Sec-Fetch-Dest: iframe) is never
    # redirected to Entra or the Hub, whatever the sign-in cache says: it is
    # proxied like any other request.
    r = s.get(
        UI + "/some/frame",
        headers={"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe", "Accept": "text/html"},
        allow_redirects=False,
    )
    check("iframe navigation is proxied, not redirected", r.status_code != 302, r.status_code)
    r = requests.get(
        UI + "/some/frame",
        headers={"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe", "Accept": "text/html"},
        allow_redirects=False,
        timeout=10,
    )
    check(
        "iframe without a session gets 403, not a login redirect",
        r.status_code == 403,
        r.status_code,
    )

    # 7b. The server's job ends (here: stopped on the Server page) and the
    # user starts a new one. The new server knows nothing of the sign-in,
    # so the router must ask again instead of trusting its cache.
    st = s.get(ROUTER + "/_assistant/status", headers={"Sec-Fetch-Mode": "cors"}).json()
    check(
        "the project directory is the site default, with no setting file",
        st.get("project_dir")
        == {
            "profile": "",
            "path": "~/assistant",
            "default_path": "~/assistant",
            "note": "",
            "choices": [],
        },
        st.get("project_dir"),
    )
    # The user's own setting file, read when the next server starts.
    home = RUN / "home" / USER
    (home / "Projects").mkdir(parents=True, exist_ok=True)
    (home / "assistant").mkdir(parents=True, exist_ok=True)
    (home / ".ssh").mkdir(parents=True, exist_ok=True)
    (home / ".config").mkdir(parents=True, exist_ok=True)
    (home / "data").mkdir(parents=True, exist_ok=True)
    (home / ".config" / "n2snassistant.json").write_text(
        json.dumps(
            {
                "profiles": {
                    "projects": {"dir": "~/Projects", "ro": ["~/data"]},
                    "assistant": {"dir": "~/assistant"},
                    "keys": {"dir": "~/.ssh"},
                    "gone": {"dir": "~/nowhere"},
                }
            }
        )
    )
    post = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "same-origin", "Accept": "text/html"}
    r = s.get(ROUTER + "/_assistant/server", allow_redirects=False)
    check(
        "the Server page shows the running server with Stop and Delete",
        r.status_code == 200
        and "Running" in r.text
        and 'value="stop"' in r.text
        and 'value="delete"' in r.text
        and 'value="start"' not in r.text
        and "Last activity" in r.text,
        r.text[:400],
    )
    check(
        "... and the versions of the assistant, the user's server and OpenCode",
        f"<th>Assistant</th><td>{__version__}</td>" in r.text
        and f"<th>OpenCode server</th><td>{__version__}</td>" in r.text
        and "<th>OpenCode</th><td>0.0.0-fake</td>" in r.text,
        r.text[-800:],
    )
    check(
        "... and the user's AI gateway usage, asked with the user's own gateway token",
        "<th>Tier</th><td>standard</td>" in r.text
        and "<th>Today</th><td>1.2M of 5M tokens (25%)" in r.text
        and "<th>This month</th><td>Not counted yet, of 100M tokens" in r.text
        and "<th>Cost</th><td>$64.23 today, $3,459.55 this month" in r.text
        and "usage metrics displayed here may lag behind usage" in r.text
        and f"{USER}@example.org" not in r.text,
        r.text[-1500:],
    )
    calls = entra_state()["usage_calls"]
    s.get(ROUTER + "/_assistant/server", allow_redirects=False)
    check(
        "... and kept a minute by the token holder",
        calls >= 1 and entra_state()["usage_calls"] == calls,
        entra_state(),
    )
    r = s.post(
        ROUTER + "/_assistant/server",
        data={"action": "stop"},
        headers={**post, "Sec-Fetch-Site": "cross-site"},
    )
    check("a cross-site Stop is refused", r.status_code == 403, r.status_code)
    r = s.post(ROUTER + "/_assistant/server", data={"action": "reboot"}, headers=post)
    check("an unknown action is refused", r.status_code == 400, r.status_code)
    r = s.post(ROUTER + "/_assistant/server", data={"action": "stop"}, headers=post)
    check(
        "Stop on the Server page goes back to the page",
        r.url == ROUTER + "/_assistant/server" and r.status_code == 200,
        f"{r.url} {r.status_code}",
    )
    deadline = time.time() + 60
    while time.time() < deadline:
        st = s.get(ROUTER + "/_assistant/status", headers={"Sec-Fetch-Mode": "cors"}).json()
        if st.get("server") == "stopped":
            break
        time.sleep(1)
    r = s.get(ROUTER + "/_assistant/server", allow_redirects=False)
    check(
        "... which then says Stopped and offers Start",
        "Stopped" in r.text and 'value="start"' in r.text and 'value="stop"' not in r.text,
        r.text[:400],
    )
    r = s.get(ROUTER + "/", allow_redirects=False)
    check(
        "a stopped server: the landing page says so and does not start it",
        r.status_code == 200
        and "Stopped" in r.text
        and "Starting" not in without_scripts(r.text)
        and '<form class="starts" method="post" action="/_assistant/signin">' in r.text
        and "Starting OpenCode; this takes a few seconds." in r.text,
        r.text[:300],
    )
    r = open_leg(s)
    check(
        "after a stop, a page load does not start the server",
        r.status_code == 200 and "OpenCode is stopped" in r.text,
        r.status_code,
    )
    r = s.post(
        ROUTER + "/_assistant/signin", data={"next": "/"}, headers=post, allow_redirects=False
    )
    check(
        "... Open on the landing page (a POST) starts it and carries on to Open",
        r.status_code == 302 and r.headers.get("Location", "").startswith("/_assistant/open?next="),
        f"{r.status_code} {r.headers.get('Location', '')}",
    )
    deadline = time.time() + 90
    while time.time() < deadline:
        st = s.get(ROUTER + "/_assistant/status", headers={"Sec-Fetch-Mode": "cors"}).json()
        if st.get("server") == "running":
            break
        time.sleep(1)
    r = s.get(UI + "/api/env", headers=api, timeout=60)
    check(
        "before its sign-in, the new server's sandbox takes no API call (old UI session)",
        r.status_code == 403,
        f"{r.status_code} {r.text[:120]}",
    )
    r = open_leg(s)
    check(
        "a new server needs a new sign-in (cache is per server)",
        r.status_code == 302 and "/oauth2/v2.0/authorize" in r.headers.get("Location", ""),
        f"{r.status_code} {r.headers.get('Location', '')[:80]}",
    )
    r = s.get(r.headers["Location"], allow_redirects=True)
    check(
        "... which completes silently, into the web UI",
        "fake opencode web ui" in r.text and r.url == UI + "/",
        f"{r.url} {r.text[:120]}",
    )
    st = s.get(ROUTER + "/_assistant/status", headers={"Sec-Fetch-Mode": "cors"}).json()
    check(
        "the new server starts with the first profile of the user's setting file",
        st.get("project_dir", {}).get("profile") == "projects"
        and st["project_dir"]["path"] == "~/Projects"
        and [(c["name"], c["path"], c["refused"]) for c in st["project_dir"]["choices"]]
        == [
            ("projects", "~/Projects", ""),
            ("assistant", "~/assistant", ""),
            ("keys", "", "~/.ssh is inside a dot-directory"),
            ("gone", "", "~/nowhere is not an existing directory"),
        ],
        st.get("project_dir"),
    )
    r = s.get(UI + "/api/env", headers=api).json()
    check(
        "... and the launcher ran there, with the profile",
        r.get("cwd", "").endswith(f"/home/{USER}/Projects")
        and r.get("argv", [])[-2:] == ["--bwprofile", "projects"],
        r,
    )
    r = s.get(ROUTER + "/", allow_redirects=False)
    check(
        "... and the landing page offers the choice, the refused ones listed",
        '<select name="profile">' in r.text
        and '<option value="projects" selected>projects (~/Projects)</option>' in r.text
        and '<option value="assistant">assistant (~/assistant)</option>' in r.text
        and '<option value="default">default (~/assistant)</option>' in r.text
        and "~/data" not in r.text
        and "Profile keys was refused: ~/.ssh is inside a dot-directory" in r.text,
        r.text[-1500:],
    )
    r = s.post(ROUTER + "/_assistant/project", data={"profile": "keys"}, headers=post)
    check("a refused profile cannot be chosen", r.status_code == 400, r.status_code)
    r = s.post(ROUTER + "/_assistant/project", data={"profile": "nosuch"}, headers=post)
    check("a profile that is not in the file cannot be chosen", r.status_code == 400)
    r = s.post(
        ROUTER + "/_assistant/project",
        data={"profile": "assistant"},
        headers={**post, "Sec-Fetch-Site": "cross-site"},
    )
    check("a cross-site switch is refused", r.status_code == 403, r.status_code)
    r = s.post(ROUTER + "/_assistant/project", data={"profile": "assistant"}, headers=post)
    check(
        "switching to another profile goes back to the landing page",
        r.url == ROUTER + "/",
        r.url,
    )
    st = s.get(ROUTER + "/_assistant/status", headers={"Sec-Fetch-Mode": "cors"}).json()
    check(
        "... and the status shows it",
        st["project_dir"]["profile"] == "assistant" and st["project_dir"]["path"] == "~/assistant",
        st["project_dir"],
    )
    r = s.get(UI + "/api/env", headers=api, timeout=60).json()
    check(
        "... and the next request starts the sandbox there",
        r.get("cwd", "").endswith(f"/home/{USER}/assistant"),
        r,
    )
    check(
        "... and it is remembered in the state file",
        json.loads((home / ".local" / "state" / "n2snassistant.json").read_text())["profile"]
        == "assistant",
    )
    r = s.post(ROUTER + "/_assistant/project", data={"profile": "default"}, headers=post)
    st = s.get(ROUTER + "/_assistant/status", headers={"Sec-Fetch-Mode": "cors"}).json()
    check(
        "switching to default leaves the profile empty",
        r.url == ROUTER + "/" and st["project_dir"]["profile"] == "",
        st["project_dir"],
    )
    r = s.get(UI + "/api/env", headers=api, timeout=60).json()
    check(
        "... and the sandbox starts with no --bwprofile",
        "--bwprofile" not in r.get("argv", []),
        r,
    )
    check(
        "... and default is remembered",
        json.loads((home / ".local" / "state" / "n2snassistant.json").read_text())["profile"]
        == "default",
    )

    # 7c. GitHub: an opt-in page, the browser's way to GitHub and back, and tokens
    # that live only in the holder (the router adds the client secret).
    gh_file = RUN / "creds" / USER / "github" / "token"
    form = {
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin",
        "Accept": "text/html",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    connect_url = ROUTER + "/_assistant/github/connect"
    callback_url = ROUTER + "/_assistant/github/callback"
    r = s.get(ROUTER + "/_assistant/github")
    check("the old github page leads to the connections page", r.url == ROUTER + PAGE, r.url)
    check(
        "github page offers to connect",
        r.status_code == 200 and "Connect GitHub" in r.text,
        f"{r.status_code} {r.text[:200]}",
    )
    check(
        "the connections page offers Home (filled), then Open the assistant",
        0
        <= r.text.find('<a class="button reversed" href="/">Home</a>')
        < r.text.find('<a class="button" href="/_assistant/open">Open the assistant</a>'),
        r.text[-600:],
    )
    check("github token file starts empty", gh_file.read_text() == "", gh_file.read_text()[:20])
    r = s.post(connect_url, headers={**form, "Sec-Fetch-Site": "cross-site"}, allow_redirects=False)
    check("cross-site connect refused", r.status_code == 403, r.status_code)
    r = s.post(connect_url, headers=form, allow_redirects=False)
    loc = r.headers.get("Location", "")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
    check(
        "connect goes to github's authorize page with pkce",
        r.status_code == 302
        and loc.startswith(GITHUB + "/login/oauth/authorize")
        and q.get("code_challenge_method") == ["S256"]
        and q.get("client_id") == ["fake-gh-client"]
        and q.get("redirect_uri") == [callback_url]
        and "client_secret" not in q,
        loc,
    )
    r = s.get(loc, allow_redirects=True)
    check(
        "github connected page",
        r.url == ROUTER + PAGE and "Connected as" in r.text and "octocat" in r.text,
        f"{r.url} {r.text[:200]}",
    )
    token = gh_file.read_text()
    check(
        "github token file written, private",
        token.startswith("ghu_") and (gh_file.stat().st_mode & 0o777) == 0o600,
        token[:8],
    )
    check(
        "code redeemed once, through the router with the secret",
        gh_state()["exchanges"] == 1 and gh_state()["refused"] == [],
        gh_state(),
    )
    # The holder can refresh before the page above has returned, so `token` may be
    # the replacement already: compare with what the fake issued, not with `token`.
    deadline = time.time() + 30
    while time.time() < deadline and not (
        gh_state()["refreshes"] >= 1 and gh_file.read_text() == gh_state()["issued"][-1]
    ):
        time.sleep(0.5)
    check(
        "holder refreshed the short-lived token through the router",
        gh_state()["refreshes"] >= 1
        and gh_file.read_text() == gh_state()["issued"][-1]
        and gh_file.read_text() != gh_state()["issued"][0],
        gh_state(),
    )
    refreshes = gh_state()["refreshes"]
    for what, client, headers in (
        ("without a token", requests, {}),
        ("with only a browser cookie", s, {"Sec-Fetch-Mode": "cors"}),
        ("with a made-up token", requests, {"Authorization": "token nonsense"}),
    ):
        for op, body in (
            ("refresh", {"refresh_token": "ghr_x"}),
            ("exchange", {"code": "c", "code_verifier": "v"}),
            ("revoke", {"access_token": "ghu_x"}),
        ):
            r = client.post(ROUTER + f"/_assistant/github/{op}", json=body, headers=headers)
            check(f"broker {op} refused {what}", r.status_code == 401, r.status_code)
    check("... and GitHub was not called", gh_state()["refreshes"] == refreshes, gh_state())
    r = s.post(connect_url, headers=form, allow_redirects=False)
    r = s.get(callback_url, params={"code": "x", "state": "wrong"}, allow_redirects=False)
    check("callback with the wrong state refused", r.status_code == 403, r.status_code)
    r = s.get(callback_url, params={"code": "x", "state": "x"}, allow_redirects=False)
    check("callback with no pending connect refused", r.status_code == 400, r.status_code)
    s.post(connect_url, headers=form, allow_redirects=False)
    cookie = [c.value for c in s.cookies if c.name == "assistant-github"][-1]
    other = requests.Session()
    other.headers.update({"Sec-Fetch-Mode": "navigate", "Accept": "text/html"})
    other.cookies.set("assistant-github", cookie, domain="127.0.0.1", path="/")
    r = hub_login(other, callback_url + "?code=x&state=y", "jroe")
    check(
        "another user's callback refused",
        r.status_code == 403 and "another JupyterHub user" in r.text,
        f"{r.status_code} {r.text[:160]}",
    )
    r = s.post(ROUTER + "/_assistant/github/disconnect", headers=form, allow_redirects=True)
    check(
        "disconnect empties the token file, revokes the token and offers to connect",
        gh_file.read_text() == ""
        and len(gh_state()["revoked"]) == 1
        and "Connect GitHub" in r.text,
        f"{gh_state()['revoked']} {r.text[:120]}",
    )
    r = s.post(connect_url, headers=form, allow_redirects=False)
    r = s.get(r.headers["Location"], allow_redirects=True)
    check("connect again", "Connected as" in r.text and gh_file.read_text().startswith("ghu_"))

    # 7c2. The same page in the app window's template: the scheme OpenCode asked for is kept,
    # every link and form stays under /_assistant/app, and the way to GitHub and back too.
    app = ROUTER + "/_assistant/app"
    r = s.get(ROUTER + PAGE)
    check(
        "the normal connections page moves into the app window, and is not the app template",
        'location.replace("/_assistant/app/connections"' in r.text
        and 'visibility = "hidden"' in r.text
        and 'class="bar"' not in r.text,
        r.text[-300:],
    )
    r = s.get(app + "/connections?scheme=dark")
    check(
        "the app connections page is the app template in the scheme asked for",
        r.status_code == 200
        and 'class="bar"' in r.text
        and '<html lang="en" data-scheme="dark">' in r.text
        and "E2E site" not in r.text
        and '<div class="panels">' in r.text
        and "Connected as" in r.text,
        f"{r.status_code} {r.text[:300]}",
    )
    check(
        "... its forms and links stay in the app",
        'action="/_assistant/app/github/disconnect"' in r.text
        and 'href="/_assistant/app/"' in r.text
        and 'action="/_assistant/github' not in r.text
        and 'href="/"' not in r.text,
        r.text[-700:],
    )
    r = s.get(app + "/server")
    check(
        "the scheme is kept for the next page",
        'class="bar"' in r.text and 'data-scheme="dark"' in r.text,
        r.text[:300],
    )
    r = s.get(app + "/")
    check(
        "the app start page is compact",
        r.status_code == 200
        and 'class="bar"' in r.text
        and "/_assistant/open" in r.text
        and "<details" not in r.text
        and "Signed in to JupyterHub" not in r.text,
        r.text[:300],
    )
    r = s.get(app + "/connections?scheme=system")
    check("any other scheme follows the system", "data-scheme" not in r.text.split("<style>")[0])
    r = s.post(app + "/github/disconnect", headers=form, allow_redirects=True)
    check(
        "disconnect in the app returns to the app page",
        r.url == app + "/connections" and "Connect GitHub" in r.text and 'class="bar"' in r.text,
        f"{r.url} {r.text[:200]}",
    )
    r = s.post(app + "/github/connect", headers=form, allow_redirects=False)
    r = s.get(r.headers["Location"], allow_redirects=True)
    check(
        "connect in the app comes back to the app page",
        r.url == app + "/connections" and "Connected as" in r.text and 'class="bar"' in r.text,
        f"{r.url} {r.text[:200]}",
    )
    r = s.post(app + "/github/renew", headers=form, allow_redirects=True)
    check("renew in the app returns to the app page", r.url == app + "/connections", r.url)

    # 7d. Slack on the same page: a read-only user token, rotating and single use. Slack
    # refuses a refresh without the app's client secret for a web redirect, so the fake is
    # started with --need-secret and the router has the secret.
    slack_file = RUN / "creds" / USER / "slack" / "token"
    slack_connect = ROUTER + "/_assistant/slack/connect"
    slack_callback = ROUTER + "/_assistant/slack/callback"
    r = s.get(ROUTER + PAGE)
    check("the page offers to connect Slack too", "Connect Slack" in r.text, r.text[:200])
    check(
        "slack token file starts empty", slack_file.read_text() == "", slack_file.read_text()[:20]
    )
    r = s.post(
        slack_connect, headers={**form, "Sec-Fetch-Site": "cross-site"}, allow_redirects=False
    )
    check("cross-site slack connect refused", r.status_code == 403, r.status_code)
    r = s.post(slack_connect, headers=form, allow_redirects=False)
    loc = r.headers.get("Location", "")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
    scopes = (q.get("user_scope") or [""])[0].split(",")
    check(
        "slack connect asks for read scopes only, with pkce",
        r.status_code == 302
        and loc.startswith(SLACK + "/oauth/v2/authorize")
        and q.get("code_challenge_method") == ["S256"]
        and q.get("client_id") == ["fake-slack-client"]
        and q.get("team") == ["EFAKE"]
        and q.get("redirect_uri") == [slack_callback]
        and "client_secret" not in q
        and "channels:read" in scopes
        and not any(
            x.endswith(":write") or x.startswith(("im:", "mpim:", "chat:")) for x in scopes
        ),
        loc,
    )
    r = s.get(loc, allow_redirects=True)
    check(
        "slack connected page",
        r.url == ROUTER + PAGE and "fake.user in fake-org" in r.text,
        f"{r.url} {r.text[:200]}",
    )
    slack_token = slack_file.read_text()
    check(
        "slack token file written, private",
        slack_token.startswith("xoxe.xoxp-") and (slack_file.stat().st_mode & 0o777) == 0o600,
        slack_token[:12],
    )
    check(
        "slack code redeemed once, with the secret",
        slack_state()["exchanges"] == 1 and slack_state()["refused"] == [],
        slack_state(),
    )
    deadline = time.time() + 30
    while time.time() < deadline and not (
        slack_state()["refreshes"] >= 1 and slack_file.read_text() == slack_state()["issued"][-1]
    ):
        time.sleep(0.5)
    check(
        "holder renewed the short-lived slack token through the router",
        slack_state()["refreshes"] >= 1
        and slack_file.read_text() == slack_state()["issued"][-1]
        and slack_file.read_text() != slack_state()["issued"][0],
        slack_state(),
    )
    st = slack_state()
    check(
        "no slack refresh token was used twice",
        st["refresh_requests"] == st["refreshes"] and "invalid_refresh_token" not in st["refused"],
        st,
    )
    before, token_before = slack_state()["refreshes"], slack_file.read_text()
    r = s.post(ROUTER + "/_assistant/slack/renew", headers=form, allow_redirects=True)
    check(
        "renew now gets a new slack token",
        slack_state()["refreshes"] == before + 1
        and slack_file.read_text() != token_before
        and "fake.user in fake-org" in r.text,
        f"{slack_state()} {r.text[:120]}",
    )
    refreshes = slack_state()["refreshes"]
    for what, client, headers in (
        ("without a token", requests, {}),
        ("with only a browser cookie", s, {"Sec-Fetch-Mode": "cors"}),
        ("with a made-up token", requests, {"Authorization": "token nonsense"}),
    ):
        for op, body in (
            ("refresh", {"refresh_token": "xoxe-1-x"}),
            ("exchange", {"code": "c", "code_verifier": "v"}),
            ("revoke", {"access_token": "xoxe.xoxp-x"}),
        ):
            r = client.post(ROUTER + f"/_assistant/slack/{op}", json=body, headers=headers)
            check(f"slack broker {op} refused {what}", r.status_code == 401, r.status_code)
    check("... and Slack was not called", slack_state()["refreshes"] == refreshes, slack_state())
    r = requests.post(
        ROUTER + "/_assistant/gitlab/refresh",
        json={},
        headers={"Authorization": "token x"},
        timeout=10,
    )
    check("an unknown provider is a 404", r.status_code == 404, r.status_code)
    r = s.post(slack_connect, headers=form, allow_redirects=False)
    r = s.get(slack_callback, params={"code": "x", "state": "wrong"}, allow_redirects=False)
    check("slack callback with the wrong state refused", r.status_code == 403, r.status_code)
    s.post(slack_connect, headers=form, allow_redirects=False)
    cookie = [c.value for c in s.cookies if c.name == "assistant-slack"][-1]
    other = requests.Session()
    other.headers.update({"Sec-Fetch-Mode": "navigate", "Accept": "text/html"})
    other.cookies.set("assistant-slack", cookie, domain="127.0.0.1", path="/")
    r = hub_login(other, slack_callback + "?code=x&state=y", "jroe")
    check(
        "another user's slack callback refused",
        r.status_code == 403 and "another JupyterHub user" in r.text,
        f"{r.status_code} {r.text[:160]}",
    )
    r = s.post(ROUTER + "/_assistant/slack/disconnect", headers=form, allow_redirects=True)
    check(
        "slack disconnect empties the file and revokes every token issued (the old ones after "
        "each refresh); github stays connected",
        slack_file.read_text() == ""
        and sorted(slack_state()["revoked"]) == sorted(slack_state()["issued"])
        and "Connect Slack" in r.text
        and gh_file.read_text().startswith("ghu_"),
        f"{slack_state()['revoked']} {r.text[:120]}",
    )
    r = s.post(slack_connect, headers=form, allow_redirects=False)
    r = s.get(r.headers["Location"], allow_redirects=True)
    check(
        "slack connect again",
        "fake.user in fake-org" in r.text and slack_file.read_text().startswith("xoxe.xoxp-"),
    )

    # 7e. Microsoft 365 on the same page: a direct Entra public client (no secret, no broker).
    m365_file = RUN / "creds" / USER / "m365" / "token"
    m365_connect = ROUTER + "/_assistant/m365/connect"
    m365_callback = ROUTER + "/_assistant/m365/callback"
    r = s.get(ROUTER + PAGE)
    check("the page offers to connect Microsoft 365 too", "Connect Microsoft 365" in r.text)
    check("m365 token file starts empty", m365_file.read_text() == "", m365_file.read_text()[:20])
    r = s.post(
        m365_connect, headers={**form, "Sec-Fetch-Site": "cross-site"}, allow_redirects=False
    )
    check("cross-site m365 connect refused", r.status_code == 403, r.status_code)
    r = s.post(m365_connect, headers=form, allow_redirects=False)
    loc = r.headers.get("Location", "")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
    scopes = (q.get("scope") or [""])[0].split()
    check(
        "m365 connect goes to Entra for read-only Graph scopes, with pkce and the login hint",
        r.status_code == 302
        and loc.startswith(ENTRA + "/tenant/oauth2/v2.0/authorize")
        and q.get("client_id") == ["fake-m365-client"]
        and q.get("code_challenge_method") == ["S256"]
        and q.get("redirect_uri") == [m365_callback]
        and q.get("login_hint") == ["jdoe@example.org"]
        and "client_secret" not in q
        and {"Mail.Read", "Calendars.Read", "offline_access"} <= set(scopes)
        and not any(x.endswith(("Write", "ReadWrite", ".Send")) for x in scopes),
        loc,
    )
    # Someone else signed in at Entra than the Hub user: nothing is kept.
    graph_fake(user="jroe@example.org")
    r = s.get(loc, allow_redirects=True)
    check(
        "m365 token of another account refused with a hint, nothing written",
        r.status_code == 400 and "wrong_account" in r.text and m365_file.read_text() == "",
        f"{r.status_code} {r.text[:160]}",
    )
    # A token with a scope that was not asked for: nothing is kept.
    graph_fake(scp="Mail.Read Mail.ReadWrite openid")
    r = s.post(m365_connect, headers=form, allow_redirects=False)
    r = s.get(r.headers["Location"], allow_redirects=True)
    check(
        "m365 token with a write scope refused, nothing written",
        r.status_code == 400 and "unexpected_token" in r.text and m365_file.read_text() == "",
        f"{r.status_code} {r.text[:160]}",
    )
    graph_fake()
    r = s.post(m365_connect, headers=form, allow_redirects=False)
    r = s.get(r.headers["Location"], allow_redirects=True)
    check(
        "m365 connected page",
        r.url == ROUTER + PAGE and "jdoe@example.org" in r.text,
        f"{r.url} {r.text[:200]}",
    )
    m365_token = m365_file.read_text()
    claims = claims_of(m365_token)
    check(
        "m365 token file holds a Graph token for the client, private",
        claims["aud"] == "https://graph.microsoft.com"
        and claims["appid"] == "fake-m365-client"
        and "Mail.ReadWrite" not in claims["scp"]
        and (m365_file.stat().st_mode & 0o777) == 0o600,
        claims,
    )
    before = entra_state()["graph_refreshes"]
    r = s.post(ROUTER + "/_assistant/m365/renew", headers=form, allow_redirects=True)
    check(
        "renew now gets a new m365 token from Entra",
        entra_state()["graph_refreshes"] == before + 1
        and m365_file.read_text() != m365_token
        and "jdoe@example.org" in r.text,
        f"{entra_state()} {r.status_code} {r.url} {r.text[-900:]}",
    )
    for op in ("exchange", "refresh", "revoke"):
        r = requests.post(
            ROUTER + f"/_assistant/m365/{op}",
            json={},
            headers={"Authorization": "token x"},
            timeout=10,
        )
        check(f"m365 has no broker {op} endpoint", r.status_code == 404, r.status_code)
    r = s.post(ROUTER + "/_assistant/m365/disconnect", headers=form, allow_redirects=True)
    check(
        "m365 disconnect empties the file; github and slack stay connected",
        m365_file.read_text() == ""
        and "Connect Microsoft 365" in r.text
        and gh_file.read_text().startswith("ghu_")
        and slack_file.read_text().startswith("xoxe.xoxp-"),
        r.text[:120],
    )
    r = s.post(m365_connect, headers=form, allow_redirects=False)
    r = s.get(r.headers["Location"], allow_redirects=True)
    check(
        "m365 connect again",
        "jdoe@example.org" in r.text and m365_file.read_text().count(".") == 2,
        r.text[:120],
    )

    # 8. Logout clears the router cookies; the next visit goes back to the Hub.
    r = s.get(ROUTER + "/_assistant/logout")
    check("logout asks first", "Sign out of the assistant" in r.text and gh_file.read_text() != "")
    r = s.post(
        ROUTER + "/_assistant/logout",
        headers={
            "Sec-Fetch-Site": "cross-site",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    check("cross-site logout refused", r.status_code == 403, r.status_code)
    r = s.post(
        ROUTER + "/_assistant/logout",
        data="",
        headers={"Origin": ROUTER, "Content-Type": "application/csp-report"},
    )
    check("a browser report cannot sign out", r.status_code == 415, r.status_code)
    # Sign out with a WebSocket of the web UI still open: it is closed too.
    ui_cookies = "; ".join(
        f"{c.name}={c.value}" for c in s.cookies if c.domain.endswith(".localhost")
    )

    async def logout_with_open_websocket():
        req = HTTPRequest(
            UI.replace("http", "ws") + "/ws", headers={"Cookie": ui_cookies, "Origin": UI}
        )
        conn = await websocket_connect(req)
        await conn.write_message("ping")
        await asyncio.wait_for(conn.read_message(), 10)
        response = await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: s.post(
                ROUTER + "/_assistant/logout",
                headers={"Origin": ROUTER, "Content-Type": "application/x-www-form-urlencoded"},
            ),
        )
        closed = await asyncio.wait_for(conn.read_message(), 10)
        return response, closed

    r, after = asyncio.run(logout_with_open_websocket())
    check("logout page", "Signed out" in r.text, r.status_code)
    check("Sign out closes the web UI's open WebSocket", after is None, after)
    check("router pages carry the icon", 'rel="icon"' in r.text and "apple-touch-icon" in r.text)
    ui = s.get(UI + "/api/info", headers=api)
    check(
        "after logout the web UI host's session is refused", ui.status_code == 403, ui.status_code
    )
    check(
        "logout also revokes the github and slack tokens and empties their files, m365 too",
        m365_file.read_text() == ""
        and gh_file.read_text() == ""
        and len(gh_state()["revoked"]) == 3
        and slack_file.read_text() == ""
        and sorted(slack_state()["revoked"]) == sorted(slack_state()["issued"]),
        f"{gh_state()['revoked']} {slack_state()['revoked']}",
    )
    r = s.get(OPEN, allow_redirects=False)
    check(
        "after logout: to hub",
        r.status_code == 302 and "/hub/api/oauth2/authorize" in r.headers.get("Location", ""),
        r.headers.get("Location"),
    )
    r = s.get(OPEN, allow_redirects=True)
    check(
        "after logout, Open asks before signing in again (no silent sign-in)",
        r.url.startswith(OPEN)
        and "Sign in again" in r.text
        and "/oauth2/v2.0/authorize" not in r.url
        and "fake opencode" not in r.text,
        f"{r.url} {r.text[:200]}",
    )
    r = s.get(ROUTER + "/_assistant/connections", allow_redirects=True)
    check(
        "after logout the Connections page asks too, and signs nothing in",
        "Sign in again" in r.text and "/oauth2/v2.0/authorize" not in r.url,
        f"{r.url} {r.text[:200]}",
    )
    r = s.post(
        ROUTER + "/_assistant/signin",
        data={"next": "/"},
        headers={"Origin": "https://evil.example"},
        allow_redirects=False,
    )
    check("a cross-site Sign in again is refused", r.status_code == 403, r.status_code)
    r = s.post(
        ROUTER + "/_assistant/signin", data={"next": "/"}, headers=post, allow_redirects=True
    )
    check(
        "Sign in again (a same-origin POST) signs in and opens the web UI",
        r.url == UI + "/" and "fake opencode web ui" in r.text,
        f"{r.url} {r.text[:200]}",
    )

    # 8a. Delete on the Server page removes the Hub's record of the server, and
    # Start makes a new one. Signed in again through the Hub's session.
    r = s.get(ROUTER + "/_assistant/server", allow_redirects=True)
    check("back on the Server page after signing in again", "Running" in r.text, r.text[:300])
    r = s.post(ROUTER + "/_assistant/server", data={"action": "delete"}, headers=post)
    hub_xsrf = [c.value for c in s.cookies if c.name == "_xsrf" and c.path == "/hub/"][-1]
    hub_api = {"X-XSRFToken": hub_xsrf, "Referer": HUB + "/hub/", "Sec-Fetch-Mode": "cors"}
    deadline = time.time() + 60
    servers = None
    while time.time() < deadline:
        model = s.get(
            HUB + f"/hub/api/users/{USER}?include_stopped_servers=1", headers=hub_api, timeout=10
        ).json()
        servers = model.get("servers")
        if servers is not None and "oc" not in servers:
            break
        time.sleep(1)
    check(
        "Delete removes the server from the user model",
        servers is not None and "oc" not in servers,
        servers,
    )
    r = s.get(ROUTER + "/_assistant/server", allow_redirects=False)
    check(
        "... and the page says No server and offers Start only",
        "No server" in r.text and 'value="start"' in r.text and 'value="delete"' not in r.text,
        r.text[:400],
    )
    r = s.post(ROUTER + "/_assistant/server", data={"action": "start"}, headers=post)
    # The Hub answers a Start once the server is up or after 10 s, so a local
    # server is often running already.
    check(
        "Start on the Server page goes back to the page",
        r.url == ROUTER + "/_assistant/server"
        and r.status_code == 200
        and ("Starting" in without_scripts(r.text) or "Running" in r.text),
        r.text[:400],
    )
    deadline = time.time() + 90
    while time.time() < deadline:
        st = s.get(ROUTER + "/_assistant/status", headers={"Sec-Fetch-Mode": "cors"}).json()
        if st.get("server") == "running":
            break
        time.sleep(1)
    r = s.get(ROUTER + "/_assistant/server", allow_redirects=False)
    check("... and then Running", "Running" in r.text and 'value="stop"' in r.text, r.text[:400])

    # 8b. The broker takes only the token of a user who holds the broker scope, which the
    # Hub gives to the members of the group Assistant.User (and narrows at every request).
    def hub_session(user):
        session = requests.Session()
        hub_login(session, HUB + "/hub/home", user)
        xsrf = [c.value for c in session.cookies if c.name == "_xsrf" and c.path == "/hub/"][-1]
        return session, {"X-XSRFToken": xsrf, "Referer": HUB + "/hub/", "Sec-Fetch-Mode": "cors"}

    def api_token(user):
        session, headers = hub_session(user)
        r = session.post(HUB + f"/hub/api/users/{user}/tokens", json={}, headers=headers)
        return r.json()["token"]

    def broker_status(token):
        return requests.post(
            ROUTER + "/_assistant/github/refresh",
            json={"refresh_token": "ghr_x"},
            headers={"Authorization": f"token {token}"},
            timeout=10,
        ).status_code

    member, outsider = api_token(USER), api_token("jroe")
    scopes = {
        who: requests.get(
            HUB + "/hub/api/user", headers={"Authorization": f"token {token}"}, timeout=10
        ).json()["scopes"]
        for who, token in (("member", member), ("outsider", outsider))
    }
    check(
        "the Hub gives the broker scope to a member of Assistant.User only",
        "custom:n2snassistant:broker" in scopes["member"]
        and "custom:n2snassistant:broker" not in scopes["outsider"],
        scopes,
    )
    check(
        "broker: a member's token reaches the provider (refused there, not here)",
        broker_status(member) == 400,
        broker_status(member),
    )
    check("broker: a Hub user outside the group is refused", broker_status(outsider) == 403)
    admin, admin_headers = hub_session("e2eadmin")
    admin_token = admin.post(
        HUB + "/hub/api/users/e2eadmin/tokens", json={}, headers=admin_headers
    ).json()["token"]
    group = HUB + "/hub/api/groups/Assistant.User/users"
    hub_admin = {"Authorization": f"token {admin_token}"}
    r = requests.delete(group, json={"users": [USER]}, headers=hub_admin, timeout=10)
    check("jdoe taken out of Assistant.User", r.status_code == 200, f"{r.status_code} {r.text}")
    check(
        "broker: the same token is refused as soon as its owner has left the group",
        broker_status(member) == 403,
        broker_status(member),
    )
    r = s.post(connect_url, headers=form, allow_redirects=False)
    r = s.get(r.headers["Location"], allow_redirects=True)
    check(
        "the running server cannot connect GitHub without the scope",
        "Connected as" not in r.text and r.status_code == 400,
        f"{r.status_code} {r.text[:200]}",
    )
    r = requests.post(group, json={"users": [USER]}, headers=hub_admin, timeout=10)
    check("jdoe back in Assistant.User", r.status_code == 200, f"{r.status_code} {r.text}")
    r = s.post(connect_url, headers=form, allow_redirects=False)
    r = s.get(r.headers["Location"], allow_redirects=True)
    check(
        "... and with it again the server connects GitHub",
        "Connected as" in r.text,
        f"{r.status_code} {r.text[:200]}",
    )

    # 9. Nothing secret reached a log (the Hub log has the router's and the servers').
    log = (RUN / "hub.log").read_text()
    for needle in ("ghu_", "ghr_", "fake-gh-secret", "xoxe"):
        check(f"{needle} is not in the hub log", needle not in log)

    print()
    if failures:
        print(f"{len(failures)} failed: {failures}")
        return 1
    print("all e2e checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
