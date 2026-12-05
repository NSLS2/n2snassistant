#!/usr/bin/env python
"""Drives the local harness like a browser would (dev/run_e2e.sh starts the
pieces). Exit status 0 when every step passes."""

from __future__ import annotations

import asyncio
import base64
import json
import pathlib
import sys
import time
import urllib.parse

import requests
from tornado.httpclient import HTTPRequest
from tornado.websocket import websocket_connect

ROUTER = "http://127.0.0.1:8700"
OPEN = ROUTER + "/?assistant=open"
HUB = "http://127.0.0.1:18000"
GITHUB = "http://127.0.0.1:8610"
SLACK = "http://127.0.0.1:8620"
ENTRA = "http://127.0.0.1:8600"
PAGE = "/_assistant/connections"
RUN = pathlib.Path("dev/.run/e2e")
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


def hub_login(session, url, user):
    """Visit a router URL and sign in at the Hub as `user` (dummy authenticator)."""
    r = session.get(url, allow_redirects=True)
    xsrf = [c.value for c in session.cookies if c.name == "_xsrf" and c.path == "/hub/"][-1]
    next_url = urllib.parse.parse_qs(urllib.parse.urlparse(r.url).query).get("next", [""])[0]
    return session.post(
        HUB + "/hub/login",
        params={"next": next_url},
        data={"username": user, "password": "x", "_xsrf": xsrf},
        allow_redirects=True,
    )


def main() -> int:
    check("hub up", wait_for(HUB + "/hub/api"))
    check("router up", wait_for(ROUTER + "/_assistant/health"))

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
        and "/_assistant/open" in r.text
        and "GitHub" in r.text
        and "Microsoft 365" in r.text,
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

    # 1. First visit: Open sends the browser to the Hub to sign in.
    r = s.get(ROUTER + "/_assistant/open", allow_redirects=True)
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
    check(
        "the starting page has the turtle, the sparkles and the status line",
        'class="turtle"' in r.text
        and 'class="spark a"' in r.text
        and 'id="msg"' in r.text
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

    # 4. Next page load: the silent Entra sign-in, then OpenCode.
    r = s.get(ROUTER + "/_assistant/open", allow_redirects=False)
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
        "fake opencode web ui" in r.text and r.url == OPEN,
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
    for who, client in (("signed in", s), ("signed out", requests)):
        bad = []
        for path, name in icons.items():
            r = client.get(ROUTER + path, timeout=10)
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
    r = s.get(OPEN, allow_redirects=False)
    check(
        "no second entra redirect",
        r.status_code == 200 and "fake opencode" in r.text,
        r.status_code,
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
    r = s.get(ROUTER + "/", headers={"Sec-Fetch-Mode": "cors"}, allow_redirects=False)
    check("a fetch of / still reaches OpenCode", "fake opencode" in r.text, r.text[:100])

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
    st = s.get(ROUTER + "/_assistant/status", headers={"Sec-Fetch-Mode": "cors"}).json()
    check(
        "the project directory is the site default, with no setting file",
        st.get("project_dir") == {"path": "~/assistant", "note": "", "choices": []},
        st.get("project_dir"),
    )
    # The user's own setting file, read when the next server starts.
    home = RUN / "home" / USER
    (home / "Projects").mkdir(parents=True, exist_ok=True)
    (home / "assistant").mkdir(parents=True, exist_ok=True)
    (home / ".ssh").mkdir(parents=True, exist_ok=True)
    (home / ".config").mkdir(parents=True, exist_ok=True)
    (home / ".config" / "n2snassistant.json").write_text(
        '{"dirs": ["~/Projects", "~/assistant", "~/.ssh", "~/nowhere"]}'
    )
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
        "a stopped server: the landing page says so and does not start it",
        r.status_code == 200 and "Stopped" in r.text and "Starting" not in r.text,
        r.text[:300],
    )
    r = s.get(ROUTER + "/_assistant/open", allow_redirects=False)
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
    r = s.get(OPEN, allow_redirects=False)
    check(
        "a new server needs a new sign-in (cache is per server)",
        r.status_code == 302 and "/oauth2/v2.0/authorize" in r.headers.get("Location", ""),
        f"{r.status_code} {r.headers.get('Location', '')[:80]}",
    )
    r = s.get(r.headers["Location"], allow_redirects=True)
    check("... which completes silently", "fake opencode web ui" in r.text, r.text[:120])
    st = s.get(ROUTER + "/_assistant/status", headers={"Sec-Fetch-Mode": "cors"}).json()
    check(
        "the new server starts in the first directory of the user's setting file",
        st.get("project_dir", {}).get("path") == "~/Projects"
        and [(c["path"], c["refused"]) for c in st["project_dir"]["choices"]]
        == [
            ("~/Projects", ""),
            ("~/assistant", ""),
            ("~/.ssh", "inside a dot-directory"),
            ("~/nowhere", "not an existing directory"),
        ],
        st.get("project_dir"),
    )
    r = s.get(ROUTER + "/api/env", headers=api).json()
    check("... and the launcher ran there", r.get("cwd", "").endswith(f"/home/{USER}/Projects"), r)
    r = s.get(ROUTER + "/", allow_redirects=False)
    check(
        "... and the landing page offers the choice, the refused ones listed",
        '<select name="path">' in r.text
        and "<option selected>~/Projects</option>" in r.text
        and "<option>~/assistant</option>" in r.text
        and "~/.ssh was refused: inside a dot-directory" in r.text,
        r.text[-1500:],
    )
    post = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "same-origin", "Accept": "text/html"}
    r = s.post(ROUTER + "/_assistant/project", data={"path": "~/.ssh"}, headers=post)
    check("a refused directory cannot be chosen", r.status_code == 400, r.status_code)
    r = s.post(ROUTER + "/_assistant/project", data={"path": "/etc"}, headers=post)
    check("a directory that is not in the list cannot be chosen", r.status_code == 400)
    r = s.post(
        ROUTER + "/_assistant/project",
        data={"path": "~/assistant"},
        headers={**post, "Sec-Fetch-Site": "cross-site"},
    )
    check("a cross-site switch is refused", r.status_code == 403, r.status_code)
    r = s.post(ROUTER + "/_assistant/project", data={"path": "~/assistant"}, headers=post)
    check(
        "switching to another listed directory goes back to the landing page",
        r.url == ROUTER + "/",
        r.url,
    )
    st = s.get(ROUTER + "/_assistant/status", headers={"Sec-Fetch-Mode": "cors"}).json()
    check(
        "... and the status shows it", st["project_dir"]["path"] == "~/assistant", st["project_dir"]
    )
    r = s.get(ROUTER + "/api/env", headers=api, timeout=60).json()
    check(
        "... and the next request starts the sandbox there",
        r.get("cwd", "").endswith(f"/home/{USER}/assistant"),
        r,
    )
    check(
        "... and it is remembered in the state file",
        json.loads((home / ".local" / "state" / "n2snassistant.json").read_text())["cwd"].endswith(
            f"/home/{USER}/assistant"
        ),
    )

    # 7c. GitHub: an opt-in page, the browser's way to GitHub and back, and tokens
    # that live only in the holder (the router adds the client secret).
    gh_file = RUN / "creds" / USER / "github" / "token"
    form = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "same-origin", "Accept": "text/html"}
    connect_url = ROUTER + "/_assistant/github/connect"
    callback_url = ROUTER + "/_assistant/github/callback"
    r = s.get(ROUTER + "/_assistant/github")
    check("the old github page leads to the connections page", r.url == ROUTER + PAGE, r.url)
    check(
        "github page offers to connect",
        r.status_code == 200 and "Connect GitHub" in r.text,
        f"{r.status_code} {r.text[:200]}",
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
    deadline = time.time() + 30
    while time.time() < deadline and gh_state()["refreshes"] < 1:
        time.sleep(0.5)
    check(
        "holder refreshed the short-lived token through the router",
        gh_state()["refreshes"] >= 1
        and gh_file.read_text().startswith("ghu_")
        and gh_file.read_text() != token,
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

    # 7d. Slack on the same page: a read-only user token, rotating and single use, with no
    # client secret on the router.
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
        "slack code redeemed once, with no client secret",
        slack_state()["exchanges"] == 1 and slack_state()["refused"] == [],
        slack_state(),
    )
    deadline = time.time() + 30
    while time.time() < deadline and slack_state()["refreshes"] < 1:
        time.sleep(0.5)
    check(
        "holder renewed the short-lived slack token through the router",
        slack_state()["refreshes"] >= 1
        and slack_file.read_text().startswith("xoxe.xoxp-")
        and slack_file.read_text() != slack_token,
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
        "slack disconnect empties the file and revokes the token; github stays connected",
        slack_file.read_text() == ""
        and len(slack_state()["revoked"]) == 1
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
    check("logout page", "Signed out" in r.text, r.status_code)
    check("router pages carry the icon", 'rel="icon"' in r.text and "apple-touch-icon" in r.text)
    check(
        "logout also revokes the github and slack tokens and empties their files, m365 too",
        m365_file.read_text() == ""
        and gh_file.read_text() == ""
        and len(gh_state()["revoked"]) == 2
        and slack_file.read_text() == ""
        and len(slack_state()["revoked"]) == 2,
        f"{gh_state()['revoked']} {slack_state()['revoked']}",
    )
    r = s.get(OPEN, allow_redirects=False)
    check(
        "after logout: to hub",
        r.status_code == 302 and "/hub/api/oauth2/authorize" in r.headers.get("Location", ""),
        r.headers.get("Location"),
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
