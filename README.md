# n2snassistant

OpenCode's web UI in the browser, through JupyterHub, as the signed-in user,
inside the `bwopencode2` sandbox (NSLS2/n2snscripts). This package holds the
two pieces that JupyterHub, jupyter-server-proxy and the sandbox launcher do
not provide.

## What is in here

| Module | Runs on | As | What it does |
| --- | --- | --- | --- |
| `n2snassistant.server` | a compute node, inside the user's Jupyter server | the user | Starts `bwopencode2 --serve-headless`, proxies `/opencode/` to it with the server's password, and keeps the user's Entra ID tokens for the site's APIs in a helper process that writes short-lived access-token files for the sandbox to mount |
| `n2snassistant.router` | the Hub host, as a Hub-managed service | a service account | Gives each user's OpenCode web UI a host name of their own: Hub OAuth sign-in with user-limited scopes, starts the user's named server, forwards HTTP, server-sent events and WebSockets through the Hub proxy with the user's own token, and relays the Entra sign-in to the user's server |

## Why

- `opencode2 serve` cannot run under a path prefix (its page loads
  `/_assets/...` and builds API URLs from the page origin), so it cannot live
  at `/user/<name>/<server>/...` like other proxied apps. The router gives each
  user's web UI a host name of their own and maps every request to the user's
  server. The
  router's own pages, OAuth callbacks and cookies are on another host name,
  which OpenCode never shares (see "Host names").
- jupyter-server-proxy connects to `localhost` only; the sandbox publishes on
  a per-user loopback address (`127.H1.H2.1`, a function of the uid). The
  extension's handler connects there and adds the server's password, which the
  browser never sees.
- A batch job has no systemd user session and no `/run/user/<uid>`, so the
  workstation token tool cannot run there. The extension's token holder does
  the Entra sign-in (authorization code with PKCE, usually silent after the
  Hub sign-in), keeps the refresh token in memory only, in a process that
  makes itself non-dumpable, and writes one-hour access tokens to a private
  per-job directory the sandbox mounts read-only.

## Request path

```text
browser -> load balancer (<label>.assistant-ui.example.org:443, a user's web UI;
                          assistant.example.org:443, the router's pages)
        -> router (Hub host; Hub OAuth on assistant.example.org,
                   a session from a one-time ticket on the user's web UI host)
        -> Hub proxy  /user/<name>/<server>/opencode/<path>   (user's Hub token)
        -> user's Jupyter server on a compute node
             -> n2snassistant.server (adds Basic auth)
             -> bwopencode2 --serve-headless  (127.H1.H2.1:<port>, in the sandbox)
```

Solid lines carry the user's traffic, dotted lines are control (sign-in,
starting the server, tokens).

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 400, "htmlLabels": true}}}%%
flowchart TB
  user(["User's browser"])
  lb["Load balancer<br/>*.assistant-ui.example.org:443 (web UI, one host per user)<br/>assistant.example.org:443 (router pages)"]

  subgraph HUB["Hub host"]
    router["<b>n2snassistant.router</b><br/>Hub-managed service<br/>Hub OAuth, user-limited scopes"]
    hub["JupyterHub<br/>Entra sign-in, starts servers"]
    chp["Hub proxy<br/>/user/&lt;name&gt;/&lt;server&gt;/..."]
  end

  subgraph NODE["Compute node: one batch job, as the user"]
    jsrv["User's Jupyter server"]
    ext["<b>n2snassistant.server</b><br/>/opencode/ proxy, adds Basic auth<br/>/assistant/auth/*, /assistant/status, /assistant/usage"]
    holder["token holder<br/>child process, not dumpable<br/>refresh token in memory only"]
    creds[("/run/.../&lt;uid&gt;/&lt;job&gt;/creds/&lt;api&gt;/token<br/>1 h, rewritten in place")]
    subgraph SBX["bwopencode2 --serve-headless"]
      oc["opencode2 serve<br/>127.H1.H2.1:&lt;port&gt;, password"]
      plugin["aifapim-entra plugin<br/>reads the token file"]
    end
  end

  entra["Microsoft Entra ID"]
  gw["AI gateway<br/>keyless product"]
  obs["Observability APIs"]

  user -->|HTTPS| lb -->|TLS| router
  user -.->|"authorize: Hub app,<br/>then Assistant app"| entra
  router -.->|"sign in,<br/>start the server"| hub
  router -->|"HTTP, SSE, WebSocket<br/>+ user's Hub token"| chp --> jsrv --- ext
  ext -.->|"begin, finish, status"| holder
  holder -.->|"redeem the PKCE code,<br/>refresh every 15 min"| entra
  holder -.->|writes| creds
  ext -->|"loopback + Basic auth"| oc
  creds -.->|"mounted read-only"| plugin
  oc --- plugin
  plugin -->|"Bearer token"| gw
  oc -.->|"skills, with tokens"| obs
  hub -.->|"batch job"| jsrv
```

### The sign-ins

Three sign-ins, two of them normally silent. The Hub sign-in and the
Assistant sign-in are deliberately separate: the Hub's token lets the router
act on the user's servers, the Assistant sign-in gives the APIs' tokens, and
neither gets the other's.

```mermaid
sequenceDiagram
  autonumber
  participant U as Browser
  participant R as Router (Hub host)
  participant H as JupyterHub
  participant E as Entra ID
  participant S as Extension (user's server)
  participant T as Token holder
  participant O as OpenCode (sandbox)

  Note over U,H: 1. Hub sign-in (already done if the user opened Jupyter before)
  U->>R: GET /
  R-->>U: redirect to the Hub's OAuth authorize
  U->>H: authorize (Hub cookie, or Entra sign-in with the Hub's app)
  H-->>U: redirect to /_assistant/oauth_callback?code
  U->>R: callback
  R->>H: code -> user-scoped token (access, read, start own servers)
  R-->>U: router cookie

  Note over R,S: 2. The user's server
  R->>H: GET /users/<name> (user token)
  alt server stopped
    R-->>U: "Start the assistant" button (page loads never start a server)
    U->>R: POST /_assistant/signin (same origin)
    R->>H: POST /users/<name>/servers/<server> {profile}
  end
  alt server starting
    R-->>U: "Starting OpenCode" page (polls /_assistant/status)
  end

  Note over U,T: 3. Assistant sign-in, prompt=none (silent while the Entra session lasts)
  R->>S: GET /assistant/status (starts the token holder if needed)
  S-->>R: signed_in: false
  R->>S: POST /assistant/auth/start
  S->>T: begin (expected user = Hub user)
  T-->>S: authorize URL (PKCE challenge, state), the verifier stays here
  S-->>R: authorize URL
  R-->>U: redirect to Entra (+ prompt=none, login_hint), state in a signed cookie
  U->>E: authorize (NSLS-II Assistant sign-in, public client)
  E-->>U: redirect to /_assistant/callback?code&state
  U->>R: callback
  R->>R: check state against the cookie, cookie user against Hub user
  R->>S: POST /assistant/auth/finish {code, state}
  S->>T: finish
  T->>E: redeem code with the verifier
  E-->>T: access, refresh, id tokens
  T->>T: id token user must be the Hub user, keep the refresh token in memory
  T->>E: refresh for the other API scopes
  T->>T: write <creds>/<api>/token (in place, every 15 min)
  T-->>S: ok, account
  S-->>R: ok
  R-->>U: redirect to the page the user asked for

  Note over U,O: 4. OpenCode, on the user's own web UI host name
  U->>R: Open: a one-time ticket for <label>.<ui host> (see "Host names")
  U->>R: GET <label>.<ui host>/ with the session cookie (a random id)
  R->>R: session id -> user and Hub token (kept by the router)
  R->>S: GET /assistant/status (once per server, then cached 10 min)
  S-->>R: signed_in: true
  R->>S: /user/<name>/<server>/opencode/ + user's Hub token
  S->>O: 127.H1.H2.1:<port> + Basic auth (the first request starts the launcher)
  O-->>U: the web UI, then /api/..., /_assets/... and WebSockets the same way
```

## Sessions, sign-ins and job restarts

- Each visit to the host name is one Hub OAuth sign-in (silent when the
  browser already has a Hub session) and, when the server reports it is not
  signed in, one Entra sign-in with `prompt=none` (silent while the Entra
  session from the Hub login lasts; one prompt otherwise). The router asks
  the server again for every new server start, so a new batch job always
  gets a fresh sign-in; the refresh token lives only in that job's holder
  process and is gone with it. Where the sign-in is required
  (`require_signin`, on with `client_id`), the server starts the sandbox only
  once the holder is signed in: any request before that, a page load or not,
  is refused (403), so a web UI session from an earlier job cannot reach the
  new job's sandbox ahead of its sign-in.
- The Entra account must be the Hub user's: the id token's
  `preferred_username` (`verify_claim`) must be `<Hub user name>@<domain>`,
  with the domain one of `AssistantServerExtension.user_domains`, compared
  without case. Any other name (another domain, a guest's) is refused with
  `wrong_account` and no token is kept. `user_domains` is required with
  `client_id`. The Microsoft 365 connection checks the same.
- An API on which the user holds no role (Entra AADSTS50105, answered as
  `invalid_grant`) is not a failure, as in `n2c-token`: its token file stays
  empty, it is listed under `no_access` in `/assistant/status`, the other
  tokens are written and the user stays signed in. A role granted later is
  picked up by the next refresh.
- OpenCode's conversations, projects and provider sign-ins are in its own
  database in the user's home (`opencode-web`, separate from the terminal
  database), so they survive the job and are back when the router starts the
  next server. An agent run interrupted by the job's end is not resumed.
- The extension's endpoints under the user's server: `/opencode/...` (the
  proxied web UI), `/assistant/auth/start`, `/assistant/auth/finish`,
  `/assistant/auth/logout`, `/assistant/status` and `/assistant/usage` (JSON,
  for the router).
  The router's own: `/_assistant/oauth_callback` (Hub OAuth),
  `/_assistant/callback` (Entra), `/_assistant/status`, `/_assistant/logout`
  (a GET asks, the sign-out is a same-origin POST), `/_assistant/health`.
  The router's access log has paths only, never the query string (OAuth codes
  and state). It leaves out the balancer's successful `/_assistant/health`
  checks, and logs a refusal (401 or 403) once a minute for each client address
  and path, because a stale browser tab asks for the event stream about once a
  second. After the Hub sign-in the router returns only to a path on its own
  host. No cookie crosses the router in either direction (the request carries
  the user's Hub token instead), so nothing in the sandbox can read the
  router's cookies or set one through a response; the extension drops
  OpenCode's `Set-Cookie` too. On
  HTTPS the router's cookies are `__Host-` cookies, which a sibling host name
  cannot set. A `token` in the query string or the `Referer` is removed
  before a request is proxied. Response headers from OpenCode that act beyond
  the page (`Set-Cookie`, `Clear-Site-Data`, `NEL`, `Report-To`,
  `Reporting-Endpoints`, `Service-Worker-Allowed`, report-only and report
  directives of a CSP) are dropped at both hops, the router's controls take
  form POSTs only, and only `/sw.js` may be fetched as a service worker.
  The router checks the CSRF rules itself for every cookie request that
  changes something, and needs JupyterHub 5.4.5 or later. Calls to a user's
  own server use a client of their own, at most three at once per user (and
  one sign-out, counted apart) and 1 MiB per answer, so a stalled server
  cannot hold the router for everyone.
  A page the router shows at an OAuth callback URL (an error, a mismatch) is
  sent with `Content-Security-Policy: sandbox`: its origin is opaque, so a
  page that opened the sign-in window cannot read an unredeemed code from its
  address. Every other path under `/_assistant/` is the router's (a sandboxed
  404) and never reaches OpenCode, as a provider may send a code to a path
  below a registered callback (Slack does).
- The extension's `/opencode/` route answers only token-authenticated
  requests (the router's): a browser with the Hub cookie would otherwise run
  OpenCode's pages on the Hub's host name, next to the user's Jupyter server.
- Sign out ends the router's and the web UI's sessions and the server's
  sign-in, and stops OpenCode (the sandbox starts again after the next
  sign-in); the router then asks for "Sign in again" (a button) before it
  signs the user in again. Stop on the Server page ends the server, its
  tokens and its connections.

## Host names

The router answers these host names, on one port:

- **The router's** (`--public-url`, for example `assistant.example.org`): the
  landing, Server and Connections pages, every `/_assistant/` route and OAuth
  callback, the Hub sign-in and the router's `__Host-` cookies. Nothing here
  is ever OpenCode's: a page load of any other path (an old link into the web
  UI) goes to Open, and anything else is a 404.
- **The web UI's**, one per user: `<label>.<ui host>` below `--ui-url` (for
  example `<label>.assistant-ui.example.org`). The label is 20 characters of an
  HMAC of the user name keyed with the router's cookie secret, so it stays the
  same for the user (what the browser keeps for OpenCode, its settings among
  it, stays too), no two users share an origin, and the host name neither
  names the user nor can be worked out by anyone but the router. A new cookie
  secret gives every user a new host name, and OpenCode's settings start again
  once: keep it in `--cookie-secret-file`. Here are only OpenCode, the icons,
  `/sw.js`, `/_assistant/health` (the balancers check each name with its own
  Host header), `/_assistant/touch-fix.js` (see Touch composer bar), a
  sandboxed 404 for the rest of `/_assistant/*`, and `/_assistant/enter`. A
  request is the user's only on their own host name, with its session cookie
  (`__Host-assistant-ui`, HttpOnly, signed). The cookie holds a random id; the
  router keeps the session (the user, their Hub token and when it began) in
  memory, at most 16 per user for a day. The token must
  still be valid for the assistant, and the user not signed out of the
  assistant since (nor before the router last started: a restart sends every
  web UI session back through Open). A page load without one, or with the
  server stopped or the Assistant sign-in due, goes back to Open on the
  router's host name. On `--ui-url`'s own host name there is no web UI: a page
  load goes to Open, which sends the browser on to the user's own, and drops
  the cookies and storage earlier versions left there. Any other name below
  it is a 404.

**Open the assistant** starts on the user's web UI host name:
`<user's ui url>/_assistant/enter?next=PATH` sets a nonce in a short-lived
HttpOnly cookie there and sends the browser to
`/_assistant/open?next=PATH&bind=HASH&at=LABEL` on the router's host name, with
the nonce's SHA-256. Open (which, without a `bind` or from another user's host
name, sends the browser to that first step) makes sure the server runs and
the Assistant sign-in is done, then mints a one-time ticket (60 s, kept in the
router's memory, with the hash) and redirects to
`<user's ui url>/_assistant/enter?ticket=...`. That turns it into a session
only on that host name and in the browser holding the matching nonce, then
redirects on to `PATH`;
so nobody can mint a ticket for their own session and hand it to someone
else's browser. On a web UI host name only a page load may come from
another site; any other request must be same-origin.

Script on a web UI host name therefore cannot press the router's buttons,
read a callback window or plant the router's cookies: all of that is on another
origin, which also refuses same-site requests; nor can it reach another
user's web UI, which is on an origin of its own. Sign out on the router's host
name ends the user's web UI sessions too.

The deployment needs DNS names and certificates for the router's host name,
`--ui-url`'s and every name below it (a wildcard, `*.assistant-ui.example.org`;
the router serves all of them on its port), and the load balancer front end
for them, which must pass the browser's `Host` on unchanged. The router's host
name must not be a name below `--ui-url`'s (those are the web UI's, or a 404).
OAuth redirect URIs stay on the router's host name.

The Hub may give each user's Jupyter server a host name of its own
(`c.JupyterHub.subdomain_host`), so that its proxy routes by `Host`. The router
still connects to `--proxy-url` and sends, as `Host`, the host name of the
server's URL in the Hub API (`abcd.hub.example.org`). The connection, and the
name TLS checks, stay the proxy's. Without `subdomain_host` that URL is a path
and the router sends the proxy's own name, as before.

## Icons

The router answers OpenCode's own icon and manifest paths itself, so the tab,
a bookmark and an installed web app show the NSLS-II Assistant instead of
OpenCode: `/favicon.ico`, `/icons/prod/{favicon.ico, favicon-96x96.png,
favicon.svg, apple-touch-icon.png, web-app-manifest-192x192.png,
web-app-manifest-512x512.png}` and `/site.webmanifest`. They need no sign-in
(browsers often fetch icons without cookies) and are cached for a day. The
router's own pages link the same icons. The page title is still OpenCode's.

The icon is the NSLS-II turtle (from NSLS2/artwork) with a `>_` mark in its
ring, in BNL teal (`#105C78`), drawn with the `nsls2-artwork` skill's helpers.
The favicons and the web app icons put it on a white tile with rounded
corners, so it stays visible on a dark tab, title bar or taskbar.
The mark is not in that skill, so the files are the source of truth, and are
kept as they are: `src/n2snassistant/router/static/` has the favicon set and
the manifest, and `assets/` has the 1024 and 512 px icon for the Slack app and
the GitHub App.

Artwork courtesy of Brookhaven National Laboratory.

## Touch composer bar

OpenCode's web UI shows a touch composer bar (`+ / @ !` and **Send**, with
Enter adding a new line) when the browser reports a device with only touch:
the media query `(hover: none) and (pointer: coarse)` up to OpenCode 2.5, and
`(hover: none)` and `(pointer: coarse)`, asked one at a time, from 2.6. A
laptop that was used as a tablet can go on reporting that with its keyboard
and touchpad attached again, so the bar appears on a laptop.

On every page load of the web UI the router adds
`<script src="/_assistant/touch-fix.js"></script>` before OpenCode's first
script, and serves that script itself (no sign-in, `TOUCH_FIX` in
`router/handlers.py`). It changes the answer to those queries
(`TOUCH_QUERIES`), as chosen for this browser on the Server page (**Touch
bar**: Hide, Show or Automatic):

- **Hide**: they never match, so no bar and Enter sends.
- **Show**: OpenCode's own answer.
- **Automatic** (nothing chosen): each also needs no device that both
  points finely and hovers (a mouse or a touchpad), so the bar is gone while
  one is attached. A browser that cannot read the narrower query keeps the
  original.

Automatic is not enough on its own: Edge on a Surface, after tablet use, was
seen reporting no mouse and no touchpad at all with the keyboard cover
attached (`any-pointer: fine` and `any-hover: hover` both false), and then
nothing a page can ask tells a laptop from a tablet. The buttons link to the
user's own web UI with `?assistant-touch-bar=hide` (or `show`, `auto`); the
script keeps the choice in that host's `localStorage`, which an app installed
from the same browser shares, and takes the parameter out of the address
before OpenCode reads it. Every other query is passed through. OpenCode 2.5 asks
the same query for dialogs (they then do not stop the page from scrolling),
which follows the same choice.

Only a `200` HTML page that comes uncompressed (the router asks for it so) and
is at most 1 MiB is changed; anything else is relayed as it is. The script was
checked against the web UI of OpenCode 2.5 (`index-mjZ1NlsZ.js`) and 2.6.6
(`initialPointer` in its `opencode-web` snippet). Check it again with every new
OpenCode version: if the queries change, the script stops working without a
sign (`TOUCH_QUERIES`, and the test that pins them).

## Pages and the landing page

`/` is a landing page, not the OpenCode web UI. Signed out, it says what the
assistant is and offers Sign in; signed in, it shows the server state, the
Assistant sign-in and the profile, with buttons for **Open the assistant**,
Connections, **Server** (see below) and Sign out, and a small JupyterHub link
under them (`/_assistant/hub`, a redirect to `<hub url>/hub/home`) for people
who also use notebooks. It never starts a server. **Sign in** is `/_assistant/signin`:
the Hub sign-in and the Assistant sign-in, as for any page load, then the
landing page, so a profile can be chosen before OpenCode starts (the sandbox
starts at the first request to the web UI). **Open the assistant** is
`/_assistant/open`: the same, then the web UI on the user's own host name (see
"Host names").

Only the user's own same-origin form POST starts a stopped server: a page load
(a link from elsewhere, a bookmark, the return from the Hub sign-in) finds the
server stopped and shows a **Start the assistant** button instead, which posts
to `/_assistant/signin` with the page to go on to. While the server is stopped,
the landing page's **Open the assistant** is that form, so the usual way in is
one click as before. The POST also counts as Sign in again after Sign out.
The Hub answers a start only when the spawn has finished, a few seconds later,
so a small page script (`START_FORM_SCRIPT` in `router/pages.py`, on every
page) disables the button of each form that can start the server (class
`starts`: the landing page, **Start the assistant**, **Sign in again** and the
Server page's **Start**), changes its label to "Starting OpenCode…" and
says so in a status line; Back to the page restores it. Without the script the
forms work the same.

### The app window's pages

An installed app (a PWA) opens the same pages in `APP_TEMPLATE`
(`router/pages.py`), built in and the same for every site: a slim bar with
Home, Connections and Server, one column (the Connections panels are two
across on a wide window), and no site header, footer or sidebar.
They are at `/_assistant/app/` (a compact start page), `/_assistant/app/connections`
and `/_assistant/app/server`, and so are their forms (`.../<provider>/connect`,
`renew`, `disconnect`, `.../server`, `.../project`). They are the same handlers
as the normal pages: a request below `/_assistant/app/` is in "app mode", the
page goes into `APP_TEMPLATE`, every link and form action that has an app
version (`app_path`) and every redirect stays under `/_assistant/app/`, and a
provider's sign-in comes back to the app page (the state cookie records it).
Sign-in, **Open the assistant** and the callbacks keep their paths. Nothing is
added to the page for a site: the help text that the site template has in its
sidebar is not shown.

The OpenCode server is started with `N2SN_ROUTER_URL`, the origin of the
router (taken from `redirect_uri`, so no extra setting). The assistant-info
plugin reads it to show its Server, Connections and Home buttons; `bwopencode2`
passes it into the sandbox. Sessions that are not started by the Assistant do
not have it.

The colours follow the OpenCode theme. A link with `?scheme=light` or
`?scheme=dark` (the assistant-info plugin adds it when it opens a page) sets the
`assistant-scheme` cookie (`HttpOnly`, 30 days, path `/`), and the page is
written with `data-scheme` and a matching `theme-color` (the window's title
bar). Any other value, such as `?scheme=system`, removes the cookie, and the
page follows the system's `prefers-color-scheme`.

On a normal page that has an app version (`/`, `/_assistant/server` and
`/_assistant/connections`, a GET that worked), the router adds a small script
right after the template's `<head>` tag (else its `<body>` tag, else its
doctype; a tag inside a comment, script or style does not count), so it runs
before any of the page and nothing can be painted first: in an installed app
window (`display-mode: standalone`, `minimal-ui` or `window-controls-overlay`)
it moves to the app version. A `scheme` parameter in the address goes with it
(`?scheme=dark` stays `?scheme=dark`); no other parameter does. The page is
hidden, in the app's background colour (the scheme in the address, else the
saved one, else the system's), while the app page is fetched (a failed move
shows it again, as it was, after 3 s), so the site's page does not flash first.
A browser tab is left alone. A site template needs nothing for this.

### The Server page

`/_assistant/server` shows the signed-in user's own assistant server (the named
server, `oc`), so nobody needs the Hub's pages to manage it: its state (Running,
Starting, Stopping, Stopped, or No server), when it started and its last
activity (US Eastern time). **Start** starts it with the site's spawn options;
**Stop** ends its job (a pending start is cancelled), files and profiles stay;
**Delete** (after a browser confirmation) also removes the Hub's record of it,
so the next Start is a new server. The actions are form POSTs, protected like
every other POST (Fetch Metadata or Origin), and always act on the user's own
server: nothing in the request names it. Delete needs the scope
`delete:servers!user` in the service's `oauth_client_allowed_scopes`; a token
issued before that scope was added gets a 403 and a page that says to sign out
and in again.

Under **Touch bar** it links to the user's own web UI with a choice for the
touch composer bar in this browser (see Touch composer bar).

The page also shows which versions run: **Assistant** (the router's
n2snassistant), **OpenCode server** (the server extension of the user's running
server, from its `/assistant/status`) and **OpenCode** (the version the
user's OpenCode server gave in `GET /api/info` when it started, which
OpenCode 2.5.1 marks experimental). One that cannot be read shows as
"unknown" (a server older than 0.1.0 does not report one); a server that
shows an older version than the router's started before an update and needs a
restart. `/_assistant/health` names the router's version too
(`{"status": "ok", "version": "..."}`), and the router logs it at start.

Under **AI gateway** it shows the user's quota tier and today's and this
month's tokens against their limits (for example "1.2M of 5M tokens (25%)"),
when each count starts again (US Eastern time), and a short note that the
figures lag and costs are approximate (the page's own words, the same as the
assistant-info plugin's, not the gateway's longer note). The
figure is `quota_used`, what counts against the limit: the gateway's quota counts
prompt and completion tokens only, so Claude cache tokens are not in it. When
`used` (every token processed) is more than twice that, it is named below. A
**Cost** row shows the gateway's cost in USD (an estimate at list prices). A
gateway that sends no `quota_used` is an older one, and `used` is shown. The
router holds no gateway token, so it asks the user's own running server
(`GET /assistant/usage`, with the user's Hub token, after
`/assistant/status`: both wait for the server's token holder, which answers one
request at a time), whose token holder asks the gateway's `GET /usage/me`
with the user's own gateway token (the `signin_api` token, as a Bearer token,
no API key). The gateway answers only about the token's owner. The holder
returns only the agreed fields (tier, the day's and the month's limit, used,
quota_used and reset time, the cost, note, as_of), never the token or the body
of an error, and keeps an answer a minute (forgotten at a sign-out or a new
sign-in): the gateway allows a few calls a minute per caller, and the sandbox's
plugin counts against the same caller. It waits at most 5 s for the whole
answer, so a slow gateway cannot hold up a sign-in queued behind it, and starts
no new request while one it gave up on is still being answered. Without
`usage_url` (the default), with the server stopped, or with a server older
than this feature, there is no section. Not signed in, it says to sign in; a
429 or any other answer that is not the figures says "Usage not available right
now"; a caller the gateway blocks (a JSON 403 with `key_blocked`) is told so.

The version comes from the installed package's metadata
(`importlib.metadata`), so a release changes only `version` in
`pyproject.toml` and `pixi.toml`.

The router relays the web UI's pages unchanged apart from one script tag (see
Touch composer bar): it adds no bar or links to them, so the way back to the
landing page, the Server page and the connections is the router's own address.

Nothing from the web UI is kept in the browser's cache: every proxied reply
goes out with `Cache-Control: no-store` in place of the caching headers
OpenCode sent (`Cache-Control`, `Expires`, `Age`, `ETag`, `Last-Modified`,
`Pragma`), a permanent redirect (`301`, `308`) as the matching temporary
one, and the browser's conditional headers (`If-None-Match`, `If-Modified-Since`,
`If-Range`) are not passed on (with `If-Range`, neither is its `Range`, so the
whole reply comes back); a `304` from OpenCode is answered `502`. The one
exception is a whole (`200`) reply to a `GET` below `/_assets/`, the web UI's
scripts and styles, whose names carry a hash of their content: the router sends
`Cache-Control: private, max-age=31536000, immutable` itself for those
(`ASSET_CACHE` in `router/proxy.py`), never what OpenCode sent, and adds
`Vary: Cookie, Service-Worker`, so a copy is reused only with the session
cookie that fetched it (a fetch of an earlier session that ends after the
hand-off cannot serve a new one) and never for the request of a service worker
script, which the router refuses and a cached copy would not reach. A page
load after the first then needs few of its hundred or so files. The hand-off
that starts a web UI session (`/_assistant/enter`) also sends
`Clear-Site-Data: "cache"`, so a session starts with nothing the browser kept
in its cache for the host name, assets included (OpenCode's settings, in the
browser's storage for the user's host name, stay). A reply is therefore always
the one OpenCode sends now, for the session that asked.

The router reads a reply from OpenCode only as fast as the browser takes it
(a large download to a slow browser waits in OpenCode, not in the router), and
a browser that has gone ends the request to OpenCode at the next piece of data.
When OpenCode fails after it has begun to answer (a timeout, a dropped
connection), the router closes the browser's connection instead of finishing the
reply, so a partial file is seen as incomplete and not kept.
A WebSocket relays at most 16 MiB unsent in each direction (`PENDING_MAX`, also
the largest message taken from OpenCode) before it is closed (`1009`), one
user's WebSockets together at most 32 MiB and everyone's 256 MiB
(`PENDING_TOTAL_MAX`; the one that would pass either is closed with `1013`, try
again later). The router pings each browser WebSocket every 30 seconds and
closes one that has not answered within 30. One user may have 256 requests, 512
asset requests (a `GET` below `/_assets/`, which are also ended after 60
seconds, `ASSETS_PER_USER`, `ASSET_TIMEOUT`) and 64 WebSockets open on their
web UI host name at once (`REQUESTS_PER_USER`, `WEBSOCKETS_PER_USER` in
`router/handlers.py`), each counted apart; one more is refused with `429`. A
page load asks for about a hundred files at once, so the limits must stay well
above that. A request counts until its reply from OpenCode is over, even when
the browser has gone. A request body to the web UI may be 16 MiB
(`--max-body-mb`) and must arrive within 120 seconds. It is read only after the
request is signed in and counted,
and must give its size (`Content-Length`): one user's bodies may hold 64 MiB at
once and everyone's 256 MiB (`BODY_PER_USER`, `BODY_TOTAL`), past which the
request is refused (`429`, `503`). Every other request body, read before
anything checks who sent it, may be 64 KiB (`UNCHECKED_BODY_MAX` in
`router/app.py`). One user may have 8
hand-offs under way (`TICKETS_PER_USER`) and 16 web UI sessions
(`SESSIONS_PER_USER`, one per browser; the oldest goes first).

Every page the router writes (the landing page, connections, sign-in messages,
errors, the waiting page) goes through one HTML template with three markers,
`%%TITLE%%`, `%%BODY%%` and `%%SCRIPT%%`. The built-in one is plain. A site
sets its own with `--page-template FILE` (`N2SNASSISTANT_PAGE_TEMPLATE`) and
serves what it needs, such as CSS, fonts and logos, with `--static-dir DIR` at
`/_assistant/static/` (no sign-in, cached for an hour). The page bodies use the
class names of the BNL web template: `button` (`reversed`, `alt2`), `boxed`
(`alt1`, `alt3`, `warn`), plus `panel`, `actions` and a `status` table. An error
from Tornado (403, 404, 500) is shown in the same template.

The waiting page (the server is starting) shows the assistant's icon, a status
line (OpenCode is starting on the cluster, usually under 30 seconds: the Hub's
own start time was 16 s at the median and 23 s at the 95th percentile over 30
days), the steps (starting the server on the cluster, then opening the
assistant: the Hub reports one state for the whole start), the one under way in
bold and marked with `aria-current`, the finished one ticked, and a
light-hearted line that changes every 8 seconds. The status line announces a
change of phase, says when a previous server is still stopping, and after 5
minutes says the cluster is busy and the request is still queued. Nothing on it
moves: the page script only updates the text. The rules are `STARTING_BODY` and
`STARTING_CSS` in `router/pages.py`; the built-in template carries the CSS, and
a site template needs the same rules (the NSLS-II one has them in its
`assistant.css`). `dev/e2e_page/` has a minimal template and static directory
for the end-to-end run.

## The user's settings file

`~/.config/n2snassistant.json` lists the user's profiles: the directory the
sandbox starts in, extra paths it mounts and ports it opens. It is read by the extension,
outside the sandbox, when the user's server starts and again whenever the
landing page needs the choices. Unknown keys are ignored.

```json
{
  "default": "myprofile1",
  "opencode": "latest",
  "profiles": {
    "myprofile1": {"dir": "~/myproject1"},
    "myprofile2": {
      "dir": "~/myproject2",
      "ro": ["~/myreadonlydir"],
      "rw": ["~/mywritabledir"],
      "publish": ["8888"],
      "host_port": ["5432:15432"]
    }
  }
}
```

The launcher reads the same file: the server starts it with `--bwprofile NAME`
(n2snscripts, `docs/bw-wrappers.md`, Profiles), and it changes to the
profile's `dir` and mounts the `ro` paths read-only and the `rw` paths
read-write, with the checks of `--ro-path` and `--rw-path` (credential
directories and `$HOME` itself are refused). The same profile works in a
terminal: `bwopencode2 --bwprofile myprofile2`. The launcher must be new enough
to know `--bwprofile`. List only narrow paths that the agent needs, never a whole
data area.

The launcher also opens the `publish` ports as `--publish` and the `host_port`
ports as `--host-port` would (`PORT[:SANDBOXPORT]`, a string or a number), with
their checks. On the Jupyter job's node that means: a `publish` port is a
server in the sandbox, reachable on that node at the user's own address
`127.H1.H2.1:PORT`, the one OpenCode's web server is on (not from the user's
browser, and not from other nodes); a `host_port` port is the node's
`127.0.0.1:PORT`, reachable in the sandbox at `127.0.0.1:SANDBOXPORT`. The
extension only checks that each is a list of strings or numbers; a port the
launcher refuses stops the sandbox from starting.

Here, `dir` must be an existing directory inside the user's home, given by
its real path (one reached through a symlink, or with a `..` in it, is
refused: the launcher reads `dir` again itself, and a link could point
elsewhere by then), not the home
itself and not inside a dot-directory (`~/.ssh`, `~/.config`, ...), and every
`ro` and `rw` path must exist. A profile without `dir` starts in the site's
`opencode_cwd` (`~/assistant`). A
refused profile stays on the landing page with its reason. A path the launcher
refuses (one on its blocked list) is not checked here: the sandbox then fails
to start, and the launcher's log says why. The directory, a profile's or the
site's, is checked again at every start: if it is reached through a symlink
(code in the sandbox can replace a directory whose parent it may write), the
start is refused until the link is removed or the profile names the real path.
Only the home itself may be reached through a link.

The older form, `{"dirs": ["~/myproject1", "~/myproject2"]}` (or `{"cwd": "..."}`
for one directory), gives one profile per directory, named after its last part
(`myproject1`, `myproject2`). `default` names the profile listed first; the others
keep the file's order. A new server starts with the first usable profile; with
none the site's `opencode_cwd` is used with no profile, and a broken file is
reported on the landing page.

The landing page's "Profile" row shows the profile and its directory, as a
drop-down and a **Switch** button (not its extra paths or ports). The drop-down
always has `default`, the site's `opencode_cwd` with no extra paths or ports
(so no profile may be called `default`), even with no settings file. A server
from before profiles (0.0.20 and older) shows only its directory and asks for
a restart. Switching posts to `/_assistant/project` (same-origin only),
which the router forwards to the user's server at `/assistant/project`: the
server accepts only a profile that is usable in the current file, stops the
sandbox, and the next request to OpenCode starts it with that profile (a few
seconds; the Jupyter job is not restarted). Anything OpenCode was running
stops with it. If the directory is inside a git repository, the launcher mounts
the whole repository.

The last choice is remembered in `$XDG_STATE_HOME/n2snassistant.json` (default
`~/.local/state`), and a new server starts with it while that profile is still
usable. It is written only by the extension, never into the user's settings
file.

The profile is chosen when the server starts and when the user switches, not
each time the sandbox starts. If the settings file is deleted, or the profile
is removed from it, while the server runs, the next start of the sandbox
(after it stops, or a switch) still passes `--bwprofile NAME`. The launcher then
finds no such profile and exits, and the page waits until
`opencode_start_timeout`. Restarting the server from JupyterHub fixes it: the
new server reads the file again, and starts in the site's default directory
when there is no file or no usable profile. A server started with no settings
file never passes `--bwprofile`.

### The OpenCode version

`"opencode"` (top level, for every profile) names another OpenCode build that
the site offers: a directory under the extension's `opencode_versions_dir`
(see Configuration). Unlike the profile, it is read each time the sandbox
starts, so a change applies at the next start (a profile switch, or Stop and
Start on the Server page) without restarting the Jupyter server. The server
then passes `--opencode2-dir <opencode_versions_dir>/<version>` to the launcher
(n2snscripts), which runs that directory's
`node_modules/@opencode/cli/bin/opencode.exe` and makes its own checks of the
directory; a launcher without the option refuses to start.

`"latest"` is the newest build the site offers (the site keeps a `latest`
directory), and `"default"` is the build the launcher installs, pinned in
`/usr/local/bin`. `"default"` is the same as leaving the key out, and works
even when `opencode_versions_dir` is empty.

Any other value must be a version name (letters, digits, `.`, `_` and `-`,
starting with a letter or digit: no `/` and no `..`) whose directory holds that
executable. Anything else, or the key while `opencode_versions_dir` is empty,
starts the launcher's default build; the reason is logged and shown on the
Server page. Without the key, or with `"default"`, nothing is passed.

The Server page's **OpenCode choice** row shows the version the running sandbox
started with ("site default" without one), the one the next start takes when
the file has changed since, and why the file's choice is refused; its
**OpenCode** row is still the version the running OpenCode reports. A newer
OpenCode upgrades the session database, so going back to an older version can
fail (the launcher's database guard keeps backups).

## Connections: GitHub, Slack, Jira and Microsoft 365 (optional)

A user can connect GitHub, Slack, Jira and Microsoft 365 at `/_assistant/connections`,
one section each (Connect, Renew now, Disconnect). The token goes to
`creds/github/token`, `creds/slack/token`, `creds/jira/token` or `creds/m365/token`
next to the others, so `gh`, the `github-pat` skill, the `slack-read` skill, the
`jira-read` skill and the `m365-read` skill work inside OpenCode. The
connections are opt-in, independent of each other and of the Entra sign-in, and
read only, except Jira, whose scopes also let it change issues. GitHub, Slack
and Jira use an OAuth app's user token; the apps' secrets must not be in a
user's job, so:

- The **token holder** keeps the PKCE verifier and the tokens, as for Entra.
  The Jupyter server sees only the code and the login name.
- The **router**, on the Hub host, makes the three calls that may need an
  app's client secret (`exchange`, `refresh`, `revoke`) at
  `/_assistant/<provider>/exchange`, `/refresh` and `/revoke`. The holder asks
  for them with the Hub API token of its server, which the router checks with
  the Hub (`GET /hub/api/user`), limited to 30 calls a minute per user, with
  revokes counted apart (30 more), so other calls never hold one back; a token
  or code over 8 KiB is refused. At most 20 of these checks run at once, on a
  client of their own, so a flood of tokens that are not valid (which no user
  limit counts) is answered with 429 and cannot slow the router's other Hub
  calls. A
  browser cookie is not accepted there, and neither is the Hub token of a user
  who may not use the assistant (403): it must carry the custom scope
  `custom:n2snassistant:broker` (see below).
- The holder keeps only the newest refresh token (both providers replace it on
  every refresh), renews a token when under `min_ttl` is left (also on
  Renew now), and revokes it when the user disconnects, signs out of the
  assistant or the server stops. Slack keeps the previous access token valid
  after a refresh, so the holder revokes it as soon as the new one is in the
  file. A refresh is never repeated within one
  attempt, because a provider's refresh token works once.
- The state of a provider that is not configured is simply absent: its routes
  answer 404, and `/_assistant/github` (the page of 0.0.8 and 0.0.9) leads to
  the connections page.
- A failed Connect or sign-in is explained in a sentence first, and the error
  code follows in a box (`error_code`, `failure` and `start_failure` in
  `router/connection_handlers.py`). A server that does not know the provider
  yet (`unknown_provider`, a server started before the provider was
  configured) is told to stop and start again on the Server page. The page
  shows the time left on a token as "about 59 min" or "about 7 h 3 min".

**The Hub's side of the broker's access check.** The broker has to know that the
user behind a Hub token may use the assistant: any Hub user has a token that
names them, and the broker holds the apps' client secrets. The Hub tells it
through the token's scopes, with three settings in the Hub configuration (the
dev Hub of this repository, `dev/jupyterhub_config.py`, has them):

```python
c.JupyterHub.custom_scopes = {
    "custom:n2snassistant:broker": {"description": "May use the router's broker"},
}
# The people who may use the assistant hold the scope through a role (here a
# Hub group; with an Entra app role, `manage_groups` and
# `auth_state_groups_key` make the roles claim the group).
c.JupyterHub.load_roles = [
    {"name": "assistant-user", "scopes": ["custom:n2snassistant:broker"], "groups": ["Assistant.User"]},
]
# The default scopes of a server's token, and the broker scope.
c.Spawner.server_token_scopes = [
    "users:activity!user",
    "access:servers!server",
    "custom:n2snassistant:broker",
]
```

The Hub gives a server's token only the scopes its owner holds, and narrows
them again at every request: a user who is taken out of the group loses the
broker at once, without restarting the server. A server that was started
before the Hub had these settings keeps a token without the scope until it is
restarted, and its connections are refused (403) until then.

**GitHub.** A GitHub App with expiring user tokens, read-only permissions and
the router's callback URL (`<public url>/_assistant/github/callback`). GitHub
needs the app's client secret to redeem the code and to refresh (PKCE does not
replace it): the router reads it from `N2SNASSISTANT_GITHUB_CLIENT_SECRET`
(never a flag). The device flow, a webhook and a private key are not used. Set
`--github-client-id` on the router and
`AssistantServerExtension.github_client_id` on the server.

A user token reaches a private repository only where the app is installed and
the user can read it; public repositories need no installation. Repositories
in a user's own account, such as private forks, need the app installed on that
account, which only its owner can do, so the app must be public (installable
by any account). Set `--github-app-slug` (`N2SNASSISTANT_GITHUB_APP_SLUG`,
for example `example-assistant` from `https://github.com/apps/example-assistant`)
and the GitHub panel of the Connections page links to the app's install page
and to the user's GitHub settings for installed apps.

**Slack.** A Slack app with PKCE and token rotation on and user scopes only
(`assets/slack-app-manifest.yaml`: read scopes, no direct-message or write
scope), redirect `<public url>/_assistant/slack/callback`. NSLS-II's Slack is a
workspace of an Enterprise organization, and the app is installed for the
**whole organization**: Slack answers with `is_enterprise_install: true`, no
`team` and the organization's `enterprise.id`, and the token reaches the
workspaces the app has been added to (the install page offers "An
organization" or "A workspace"; the authorize URL carries the organization ID
as `team` so the organization is preselected). Some Slack methods
(`conversations.list`, `search.messages`, `users.list`, `usergroups.list`, ...)
need a `team_id` with such a token; passing one is harmless for a workspace
token. Set `--slack-client-id` and `--slack-enterprise-id` (the only
organization whose tokens are accepted) on the router and
`AssistantServerExtension.slack_client_id` and `slack_org_id` on the server. The
router refuses, and revokes, a token for a single workspace or for another
organization (`wrong_organization`: the page says to choose "An organization"),
and one that does not expire; it checks the same on every refresh (`auth.test`
with the new token, tried once more after a brief failure) and revokes a new
token that fails; one it could not check is not kept either. Slack takes the code
exchange without the app's client secret (PKCE), but refuses a refresh without
it for this web redirect (checked on 2026-12-05: `client_secret_needed`), so
the router needs `N2SNASSISTANT_SLACK_CLIENT_SECRET`. Without it connecting
works, and Renew now and every later refresh fail with `client_secret_needed`,
which the page names.
The secret stays on the router, as GitHub's does.

**Jira.** An Atlassian OAuth 2.0 (3LO) app (private by default: turn on sharing
under Distribution so other people can authorize it), callback
`<public url>/_assistant/jira/callback`. Atlassian needs the app's client secret
to redeem the code and to refresh, so it stays on the router
(`N2SNASSISTANT_JIRA_CLIENT_SECRET`), as GitHub's does. Set `--jira-client-id`
on the router and `AssistantServerExtension.jira_client_id` on the server. The
Atlassian Government Cloud has its own addresses: set `--jira-auth-url` /
`--jira-api-url` on the router (`https://auth.atlassian-us-gov-mod.com`,
`https://api.atlassian-us-gov-mod.com`) and `jira_auth_url` / `jira_audience`
on the server (the second is the API host without `https://`). The scopes
(`jira_scopes`, default `read:jira-work`, `read:jira-user`, `write:jira-work`
and `offline_access`) must be added to the app; `offline_access` gives the
refresh token. The name shown on the page comes from Jira's `myself` on the
first site the token reaches, so the app needs no User identity API
(`read:me`). Atlassian documents no PKCE for this flow, but the holder's
challenge is in the authorize URL, so the verifier is sent back when the code is
redeemed (it works whether Atlassian honours the challenge or not). The page
shows Atlassian's own `error` text when a request is refused. The refresh token
rotates on every refresh (90 days of inactivity
ends it), and documents no revoke call, so Disconnect only forgets the tokens;
the grant is removed in the person's Atlassian account. The access token
lasts an hour and is renewed like the others.

**Microsoft 365.** Mail and calendar, read only. It needs no secret, so the
router is not involved beyond the page and the callback: it is another Entra
**public client** (a different app from the sign-in, so the sign-in's refresh
token cannot get a mail token), and the token holder redeems the code and
refreshes at the Entra token endpoint itself. The delegated Graph scopes
(`m365_scopes`, default `User.Read`, `Mail.Read`, `Calendars.Read`,
`Calendars.Read.Shared`) are consented for all users on the Entra app, and
assignment to the app decides who may connect. Set `--m365` on the router
(no ID or secret) and `AssistantServerExtension.m365_client_id` on the server,
and register `<public url>/_assistant/m365/callback` as a public client redirect
URI. The holder keeps a token only if the tenant is the sign-in's, the audience
is Microsoft Graph, the client is the app, the scopes are only those asked for
(a write scope or an application role is refused: `unexpected_token`) and the
person is the Hub user (`wrong_account`; the browser also gets `login_hint`).
It checks the same on every refresh and disconnects if a token no longer
qualifies. Disconnect, sign-out and the end of the job drop the refresh token
and empty the file.

## Configuration

The router is started by the Hub (`c.JupyterHub.services`); see the docstring
of `n2snassistant.router.app`. The extension is enabled by installing the
package and configured in `jupyter_server_config.py`; see the docstring of
`n2snassistant.server.app`. Both need, from the site: an Entra public client
with the API scopes pre-authorised, a per-job private directory for the token
files (a Slurm prolog, for example), and a launcher that understands
`--serve-headless`.

To let users pick an OpenCode version (see The OpenCode version), set
`opencode_versions_dir` to the directory of the builds the site offers, one
directory per version (for example `/opt/example/opencode2/2.6.0`), each an
npm project with `@opencode/cli`. Empty, the default, turns the setting off.
The launcher must know `--opencode2-dir` and accept the same directory.

To show the AI gateway usage on the Server page, set `usage_url` to the
gateway's usage address (for example `https://gateway.example.org/usage/me`).
It must be https; redirects are refused, and like the authority it is fixed
when the token holder starts.

Learned from the first deployment, for the single-user server's environment:

- Give `launcher` the full path. A batch job's PATH is not a login shell's;
  the extension logs an error at startup when the launcher is not found.
- The token holder uses the server's `https_proxy`/`http_proxy` to reach
  Entra. A proxy the compute node cannot reach makes every sign-in time out
  (`request_failed: ... (via https_proxy=...)` in the status, with the
  proxy's host and port only); unset the variables for the server when the
  node has direct access.
- Readiness of the OpenCode web server is checked with `GET /api/info` and
  the session's password. `/global/health` is not an API: OpenCode serves
  the web UI's page for it. The password is sent only once every socket
  listening on the port (`/proc/net/tcp`) belongs to the server's own user,
  and every proxied request checks it again (simpervisor restarts a launcher
  that fails on the same port with the same password): a port another user
  on the node holds is refused with 503, and a `/proc/net/tcp` that cannot be
  read counts as not ready. The server runs on Linux only: on a system without
  `/proc/net/tcp` the owner cannot be told and the password is not sent,
  unless `unverified_listener` is set, which the development harness does on
  macOS (a single-user machine) and nothing else should.

## Development

```bash
pixi install
pixi run test          # unit tests
pixi run e2e           # local JupyterHub + fake bwopencode2 + fake Entra
pixi run -e dev lint   # pre-commit hooks
```

See `dev/README.md` for the local end-to-end harness.

## License

BSD 3-Clause, see `LICENSE`. The software resulted from work developed under
U.S. Government Contract No. DE-SC0012704; see `LICENSE_README` for the terms
that apply.
