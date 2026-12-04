#!/usr/bin/env python
"""Drives the local harness like a browser would (dev/run_e2e.sh starts the
pieces). Exit status 0 when every step passes."""

from __future__ import annotations

import asyncio
import json
import sys
import time
import urllib.parse

import requests
from tornado.httpclient import HTTPRequest
from tornado.websocket import websocket_connect

ROUTER = "http://127.0.0.1:8700"
HUB = "http://127.0.0.1:18000"
USER = "jdoe"
failures = []


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f": {detail}"))
    if not cond:
        failures.append(name)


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


def main() -> int:
    check("hub up", wait_for(HUB + "/hub/api"))
    check("router up", wait_for(ROUTER + "/_assistant/health"))

    s = requests.Session()
    s.headers["Sec-Fetch-Mode"] = "navigate"
    s.headers["Accept"] = "text/html"

    # 1. First visit: the router sends the browser to the Hub to sign in.
    r = s.get(ROUTER + "/", allow_redirects=True)
    check("redirected to hub login", "/hub/login" in r.url, r.url)
    xsrf = [c.value for c in s.cookies if c.name == "_xsrf" and c.path == "/hub/"][-1]
    next_url = urllib.parse.parse_qs(urllib.parse.urlparse(r.url).query).get("next", [""])[0]
    r = s.post(
        HUB + "/hub/login",
        params={"next": next_url},
        data={"username": USER, "password": "x", "_xsrf": xsrf},
        allow_redirects=True,
    )
    # 2. Hub OAuth completes (no confirm page), server is stopped: starting page.
    check(
        "back on router after hub oauth",
        r.url.startswith(ROUTER),
        f"{r.url} {r.status_code} {r.text[:300]!r}",
    )
    check("starting page", "Starting your assistant" in r.text, r.text[:300])

    # 3. Wait for the named server.
    deadline = time.time() + 90
    status = {}
    while time.time() < deadline:
        status = s.get(ROUTER + "/_assistant/status", headers={"Sec-Fetch-Mode": "cors"}).json()
        if status.get("server") == "running":
            break
        time.sleep(1)
    check("server oc running", status.get("server") == "running", json.dumps(status))

    # 4. Next page load: the silent Entra sign-in, then OpenCode.
    r = s.get(ROUTER + "/", allow_redirects=False)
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
        "opencode page after sign-in",
        "fake opencode web ui" in r.text and r.url == ROUTER + "/",
        f"{r.url} {r.text[:200]}",
    )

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
    r = s.get(ROUTER + "/_assets/app.js", headers=api)
    check("asset at absolute path", r.ok and "fakeOpencode" in r.text, r.status_code)
    r = s.get(ROUTER + "/api/info", headers=api)
    check(
        "api with basic auth added upstream",
        r.ok and r.json().get("name") == "fake-opencode",
        r.text[:200],
    )
    r = s.post(ROUTER + "/api/echo", data="hello", headers=api)
    check("api post", r.ok and r.json().get("echo") == "hello", r.text[:200])
    r = s.post(ROUTER + "/api/echo", data="x", headers={**api, "Sec-Fetch-Site": "cross-site"})
    check("cross-site post refused", r.status_code == 403, r.status_code)
    r = s.post(
        ROUTER + "/api/echo", data="x", headers={"Accept": "*/*", "Origin": "https://evil.example"}
    )
    check("foreign-origin post refused", r.status_code == 403, r.status_code)
    r = s.get(ROUTER + "/api/env", headers=api).json()
    check("token file visible to launcher", r.get("token_present") is True, json.dumps(r))
    check(
        "launcher cwd under home",
        r.get("cwd", "").endswith(f"/home/{USER}/assistant"),
        r.get("cwd"),
    )
    # Server-sent events arrive progressively, asked for as a browser does ("*/*").
    t0 = time.time()
    chunks = []
    with s.get(ROUTER + "/api/event", headers=api, stream=True) as r:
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
    for who, client in (("signed in", s), ("signed out", requests)):
        r = client.get(ROUTER + "/sw.js", timeout=10)
        check(
            f"sw.js is the router's removing worker ({who})",
            r.status_code == 200
            and "unregister" in r.text
            and "fake opencode" not in r.text
            and r.headers.get("Cache-Control") == "no-store",
            (r.status_code, r.headers.get("Cache-Control"), r.text[:60]),
        )
    # Unauthenticated API request: 403, never forwarded.
    r = requests.get(ROUTER + "/api/info", headers=api, timeout=10)
    check("no cookie -> 403", r.status_code == 403, r.status_code)

    # 6. WebSocket through router, hub proxy, server extension, launcher.
    cookie_header = "; ".join(f"{k}={v}" for k, v in s.cookies.get_dict().items())

    async def ws():
        req = HTTPRequest(
            ROUTER.replace("http", "ws") + "/ws",
            headers={"Cookie": cookie_header, "Origin": ROUTER},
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

    # 7. A second page load does not sign in again (cached, and already signed in).
    r = s.get(ROUTER + "/", allow_redirects=False)
    check(
        "no second entra redirect",
        r.status_code == 200 and "fake opencode" in r.text,
        r.status_code,
    )

    # 7a. A frame inside OpenCode's page (Sec-Fetch-Dest: iframe) is never
    # redirected to Entra or the Hub, whatever the sign-in cache says: it is
    # proxied like any other request.
    r = s.get(
        ROUTER + "/some/frame",
        headers={"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe", "Accept": "text/html"},
        allow_redirects=False,
    )
    check("iframe navigation is proxied, not redirected", r.status_code != 302, r.status_code)
    r = requests.get(
        ROUTER + "/some/frame",
        headers={"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe", "Accept": "text/html"},
        allow_redirects=False,
        timeout=10,
    )
    check(
        "iframe without a session gets 403, not a login redirect",
        r.status_code == 403,
        r.status_code,
    )

    # 7b. The server's job ends (here: stopped through the Hub API) and the
    # router starts a new one. The new server knows nothing of the sign-in,
    # so the router must ask again instead of trusting its cache.
    hub_xsrf = [c.value for c in s.cookies if c.name == "_xsrf" and c.path == "/hub/"][-1]
    r = s.delete(
        HUB + f"/hub/api/users/{USER}/servers/oc",
        headers={"X-XSRFToken": hub_xsrf, "Referer": HUB + "/hub/", "Sec-Fetch-Mode": "cors"},
        timeout=30,
    )
    check("server stopped through the hub", r.status_code in (202, 204), r.status_code)
    deadline = time.time() + 60
    while time.time() < deadline:
        st = s.get(ROUTER + "/_assistant/status", headers={"Sec-Fetch-Mode": "cors"}).json()
        if st.get("server") == "stopped":
            break
        time.sleep(1)
    r = s.get(ROUTER + "/", allow_redirects=False)
    check(
        "after a stop, the router starts the server again",
        r.status_code == 200 and "Starting" in r.text,
        r.status_code,
    )
    deadline = time.time() + 90
    while time.time() < deadline:
        st = s.get(ROUTER + "/_assistant/status", headers={"Sec-Fetch-Mode": "cors"}).json()
        if st.get("server") == "running":
            break
        time.sleep(1)
    r = s.get(ROUTER + "/", allow_redirects=False)
    check(
        "a new server needs a new sign-in (cache is per server)",
        r.status_code == 302 and "/oauth2/v2.0/authorize" in r.headers.get("Location", ""),
        f"{r.status_code} {r.headers.get('Location', '')[:80]}",
    )
    r = s.get(r.headers["Location"], allow_redirects=True)
    check("... which completes silently", "fake opencode web ui" in r.text, r.text[:120])

    # 8. Logout clears the router cookies; the next visit goes back to the Hub.
    r = s.get(ROUTER + "/_assistant/logout")
    check("logout page", "Signed out" in r.text, r.status_code)
    r = s.get(ROUTER + "/", allow_redirects=False)
    check(
        "after logout: to hub",
        r.status_code == 302 and "/hub/api/oauth2/authorize" in r.headers.get("Location", ""),
        r.headers.get("Location"),
    )

    print()
    if failures:
        print(f"{len(failures)} failed: {failures}")
        return 1
    print("all e2e checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
