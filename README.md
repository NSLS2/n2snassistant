# n2snassistant

OpenCode's web UI in the browser, through JupyterHub, as the signed-in user,
inside the `bwopencode2` sandbox (NSLS2/n2snscripts). This package holds the
two pieces that JupyterHub, jupyter-server-proxy and the sandbox launcher do
not provide.

## What is in here

| Module | Runs on | As | What it does |
| --- | --- | --- | --- |
| `n2snassistant.server` | a compute node, inside the user's Jupyter server | the user | Starts `bwopencode2 --serve-headless`, proxies `/opencode/` to it with the server's password, and keeps the user's Entra ID tokens for the site's APIs in a helper process that writes short-lived access-token files for the sandbox to mount |
| `n2snassistant.router` | the Hub host, as a Hub-managed service | a service account | Gives the OpenCode web UI its own host name: Hub OAuth sign-in with user-limited scopes, starts the user's named server, forwards HTTP, server-sent events and WebSockets through the Hub proxy with the user's own token, and relays the Entra sign-in to the user's server |

## Why

- `opencode2 serve` cannot run under a path prefix (its page loads
  `/_assets/...` and builds API URLs from the page origin), so it cannot live
  at `/user/<name>/<server>/...` like other proxied apps. The router gives it a
  host name of its own and maps every request to the user's server.
- jupyter-server-proxy connects to `localhost` only; the sandbox publishes on
  a per-user loopback address (`127.H1.H2.1`, a function of the uid). The
  extension's handler connects there and adds the server's password, which the
  browser never sees.
- A batch job has no systemd user session and no `/run/user/<uid>`, so the
  workstation token tool cannot run there. The extension's token holder does
  the Entra sign-in (authorization code with PKCE, usually silent after the
  Hub sign-in), keeps the refresh token in memory only, in a process other
  processes of the user cannot read, and writes one-hour access tokens to a
  private per-job directory the sandbox mounts read-only.

## Request path

```text
browser -> load balancer (assistant.example.org:443)
        -> router (Hub host, Hub OAuth)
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
  lb["Load balancer<br/>assistant.example.org:443"]

  subgraph HUB["Hub host"]
    router["<b>n2snassistant.router</b><br/>Hub-managed service<br/>Hub OAuth, user-limited scopes"]
    hub["JupyterHub<br/>Entra sign-in, starts servers"]
    chp["Hub proxy<br/>/user/&lt;name&gt;/&lt;server&gt;/..."]
  end

  subgraph NODE["Compute node: one batch job, as the user"]
    jsrv["User's Jupyter server"]
    ext["<b>n2snassistant.server</b><br/>/opencode/ proxy, adds Basic auth<br/>/assistant/auth/*, /assistant/status"]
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
  alt server not running
    R->>H: POST /users/<name>/servers/<server> {profile}
    R-->>U: "Starting your assistant" page (polls /_assistant/status)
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

  Note over U,O: 4. OpenCode
  U->>R: GET /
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
  process and is gone with it.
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
  `/assistant/auth/logout` and `/assistant/status` (JSON, for the router).
  The router's own: `/_assistant/oauth_callback` (Hub OAuth),
  `/_assistant/callback` (Entra), `/_assistant/status`, `/_assistant/logout`,
  `/_assistant/health`.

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
The mark is not in that skill, so the files are the source of truth, and are
kept as they are: `src/n2snassistant/router/static/` has the favicon set and
the manifest, and `assets/` has the 1024 and 512 px icon for the Slack app and
the GitHub App.

Artwork courtesy of Brookhaven National Laboratory.

## Pages and the landing page

`/` is a landing page, not the OpenCode web UI. Signed out, it says what the
assistant is and offers Sign in; signed in, it shows the server state and the
Assistant sign-in, with buttons for **Open the assistant**,
Connections, JupyterHub (`/_assistant/hub`, a redirect to `<hub url>/hub/home`)
and Sign out. It never starts a server. **Open the assistant** is
`/_assistant/open`: the server started and signed in as for any page load, then
the web UI at `/?assistant=open`. Only a top-level page load of `/` without that
query is the landing page; every other request (a `fetch` of `/`, any other
path) reaches OpenCode as before, so a reload of OpenCode's own home page shows
the landing page again.

Every page the router writes (the landing page, connections, sign-in messages,
errors, the waiting page) goes through one HTML template with three markers,
`%%TITLE%%`, `%%BODY%%` and `%%SCRIPT%%`. The built-in one is plain. A site
sets its own with `--page-template FILE` (`N2SNASSISTANT_PAGE_TEMPLATE`) and
serves what it needs, such as CSS, fonts and logos, with `--static-dir DIR` at
`/_assistant/static/` (no sign-in, cached for an hour). The page bodies use the
class names of the BNL web template: `button` (`reversed`, `alt2`), `boxed`
(`alt1`, `alt3`, `warn`), plus `panel`, `actions` and a `status` table. An error
from Tornado (403, 404, 500) is shown in the same template.

The waiting page (the server is starting) shows the assistant's icon, the NSLS-II
turtle, with a lime bunch going round its ring, two twinkling AI sparkles and a
blinking cursor in its `>_` mark, a status line from the Hub's state ("Waiting
for a place on the cluster…", then "Almost ready…", and after 5 minutes a note
that the cluster may be busy) and one of five jokes, changing every 6 seconds.
It is a few lines of inline SVG and CSS (`STARTING_BODY` and `STARTING_CSS` in
`router/pages.py`; the ring's geometry is measured on the 512 px icon), with no
animation library. The built-in template carries the CSS; a site template needs
the same rules (the NSLS-II one has them in its `assistant.css`). With "reduce
motion" set, nothing spins: the beam pulses and the jokes change every 12
seconds without a fade. `dev/e2e_page/` has
a minimal template and static directory for the end-to-end run.

## The user's settings file

`~/.config/n2snassistant.json` lists the directories the sandbox may start in.
It is read by the extension, outside the sandbox, when the user's server starts
and again whenever the landing page needs the choices. Unknown keys are ignored.

```json
{"dirs": ["~/Projects", "~/assistant"]}
```

Each entry must be an existing directory inside the user's home (symlinks
resolved), not the home itself and not inside a dot-directory (`~/.ssh`,
`~/.config`, ...). A refused entry stays on the landing page with its reason.
`cwd` (one directory) is the same as a one-entry `dirs`. The first usable entry
is where a new server starts; with no usable entry the site's `opencode_cwd`
(`~/assistant`) is used, and a broken file is reported on the landing page.

With more than one directory the landing page's "Project directory" row is a
drop-down and a **Switch** button. Switching posts to `/_assistant/project`
(same-origin only), which the router forwards to the user's server at
`/assistant/project`: the server accepts only a directory that is in the
current, checked list, stops the sandbox, and the next request to OpenCode
starts it there (a few seconds; the Jupyter job is not restarted). Anything
OpenCode was running stops with it. If the directory is inside a git
repository, the launcher mounts the whole repository.

The last choice is remembered in `$XDG_STATE_HOME/n2snassistant.json` (default
`~/.local/state`), and a new server starts there while that directory is still
listed and usable. It is written only by the extension, never into the user's
settings file.

## Connections: GitHub, Slack and Microsoft 365 (optional)

A user can connect GitHub, Slack and Microsoft 365 at `/_assistant/connections`,
one section each (Connect, Renew now, Disconnect). The token goes to
`creds/github/token`, `creds/slack/token` or `creds/m365/token` next to the
others, so `gh`, the `github-pat` skill, the `slack-read` skill and the
`m365-read` skill work inside OpenCode. The connections are opt-in, independent
of each other and of the Entra sign-in, and read only. GitHub and Slack use an
OAuth app's user token; the apps' secrets must not be in a user's job, so:

- The **token holder** keeps the PKCE verifier and the tokens, as for Entra.
  The Jupyter server sees only the code and the login name.
- The **router**, on the Hub host, makes the three calls that may need an
  app's client secret (`exchange`, `refresh`, `revoke`) at
  `/_assistant/<provider>/exchange`, `/refresh` and `/revoke`. The holder asks
  for them with the Hub API token of its server, which the router checks with
  the Hub (`GET /hub/api/user`), limited to 30 calls a minute per user. A
  browser cookie is not accepted there.
- The holder keeps only the newest refresh token (both providers replace it on
  every refresh), renews a token when under `min_ttl` is left (also on
  Renew now), and revokes it when the user disconnects, signs out of the
  assistant or the server stops. A refresh is never repeated within one
  attempt, because a provider's refresh token works once.
- The state of a provider that is not configured is simply absent: its routes
  answer 404, and `/_assistant/github` (the page of 0.0.8 and 0.0.9) leads to
  the connections page.

**GitHub.** A GitHub App with expiring user tokens, read-only permissions and
the router's callback URL (`<public url>/_assistant/github/callback`). GitHub
needs the app's client secret to redeem the code and to refresh (PKCE does not
replace it): the router reads it from `N2SNASSISTANT_GITHUB_CLIENT_SECRET`
(never a flag). The device flow, a webhook and a private key are not used. Set
`--github-client-id` on the router and
`AssistantServerExtension.github_client_id` on the server.

**Slack.** A Slack app with PKCE and token rotation on and user scopes only
(`assets/slack-app-manifest.yaml`: read scopes, no direct messages, no write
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
and one that does not expire. Slack takes the code exchange without the app's client
secret (PKCE), but refuses a refresh without it for this web redirect (checked on
2026-12-05: `client_secret_needed`), so the router needs
`N2SNASSISTANT_SLACK_CLIENT_SECRET`. Without it connecting works, and Renew now
and every later refresh fail with `client_secret_needed`, which the page names.
The secret stays on the router, as GitHub's does.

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
qualifies. Entra has no call to revoke one access token: Disconnect, sign-out
and the end of the job drop the refresh token and empty the file, but a token
that was already issued is valid until it expires (60 to 90 minutes).

## Configuration

The router is started by the Hub (`c.JupyterHub.services`); see the docstring
of `n2snassistant.router.app`. The extension is enabled by installing the
package and configured in `jupyter_server_config.py`; see the docstring of
`n2snassistant.server.app`. Both need, from the site: an Entra public client
with the API scopes pre-authorised, a per-job private directory for the token
files (a Slurm prolog, for example), and a launcher that understands
`--serve-headless`.

Learned from the first deployment, for the single-user server's environment:

- Give `launcher` the full path. A batch job's PATH is not a login shell's;
  the extension logs an error at startup when the launcher is not found.
- The token holder uses the server's `https_proxy`/`http_proxy` to reach
  Entra. A proxy the compute node cannot reach makes every sign-in time out
  (`request_failed: ... (via https_proxy=...)` in the status); unset the
  variables for the server when the node has direct access.
- Readiness of the OpenCode web server is checked with `GET /api/info` and
  the session's password. `/global/health` is not an API: OpenCode serves
  the web UI's page for it.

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
