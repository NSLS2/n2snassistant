# Local test harness

Everything here runs on a developer machine with no access to NSLS-II hosts.
Two things cannot run here and are replaced by fakes: the bubblewrap sandbox
launcher and Microsoft Entra ID. Everything else is the real software
(JupyterHub 5 with configurable-http-proxy, jupyter_server, jupyter-server-proxy,
this package).

| File | What |
| --- | --- |
| `fake_bwopencode2.py` | Stands in for `bwopencode2 --serve-headless --serve-port P --n2c-token all [--bwprofile NAME]`: listens on the publish address, `/` and `/global/health` are open, `/api/*` need Basic auth `opencode:$BWOPENCODE2_SERVE_PASSWORD`, `/api/event` streams server-sent events, `/ws` echoes WebSocket messages, `/api/env` reports the environment it got (working directory, arguments, creds dir, token file present) |
| `fake_bwopencode2.py` icons | `/icons/prod/*`, `/favicon.ico` and `/site.webmanifest` answer "fake opencode icon", so the tests can see that the router's own icons win |
| `fake_slack.py` | The Slack endpoints of a rotating PKCE user-token sign-in that the router uses: `authorize` (redirects straight back with a code), `oauth.v2.access` (code with the PKCE check, or a refresh token that works once; the first token is under `authed_user`, a refresh has it at the top; every answer is 200 with `ok`), `auth.test`, `auth.revoke` and `/_test/state`. Its first access token lives 1200 s, so the holder refreshes it at once. `CONFIG` makes a test change the workspace, turn rotation off, require the client secret or lose a refresh answer; `--need-secret` starts it requiring the secret, as Slack does for a refresh with a web redirect (`run_e2e.sh` does, and the router has the secret); `tests/test_slack_app.py` runs it in-process |
| `fake_github.py` | The GitHub App user-token endpoints the router uses: `authorize` (redirects straight back with a code), `access_token` (code with the PKCE check and the client secret, or a refresh token with rotation; a refusal is a 200 with an `error`, as on GitHub), `/api/user`, token revocation, and `/_test/state` for the tests (it lists the access tokens issued, in order). Its first access token lives 1200 s, so the holder refreshes it at once |
| `fake_entra.py` | The two Entra v2.0 endpoints the holder uses: `authorize` (redirects straight back with a code; honours `prompt=none` when `FAKE_ENTRA_NO_SESSION=1`) and `token` (authorization code with the PKCE check, refresh token with rotation). Signed-in user: `FAKE_ENTRA_USER`, default `jdoe@example.org` |
| `smoke_server.sh` | The server extension alone: a bare `jupyter server` + the two fakes, driven with curl. About 20 checks |
| `jupyterhub_config.py`, `e2e_server_config/` | A local JupyterHub (dummy sign-in with a password new for every run, single-user servers as local processes, the router as a Hub-managed service on port 8700) and the extension settings its single-user servers read |
| `run_e2e.sh`, `e2e_test.py` | Start the Hub and the fakes, then drive the whole chain like a browser: Hub OAuth, the starting page, the silent Entra sign-in, page, asset, API, SSE, WebSocket, CSRF refusals, logout, a server restart needing a new sign-in. About 35 checks |

## Running

```bash
pixi run bash dev/smoke_server.sh
pixi run e2e               # all checks, then everything is stopped
KEEP=1 pixi run e2e        # leave it up: http://127.0.0.1:8700, user jdoe, password in dev/.run/e2e/hub-password
```

Ports used: 18000 (Hub proxy), 18001 (proxy API), 18081 (Hub), 8700 (router),
8600 (fake Entra), 8899 (smoke test server). State and logs go to `dev/.run/`
(ignored by git). A run stops leftovers of an earlier one first.

The router's pages are on `127.0.0.1:8700`; the web UI is on the user's own
name below `localhost`, `<label>.localhost:8700` (the end-to-end test learns
it from the router's redirect). The machine must resolve names under
`.localhost` to the loopback address, as systemd's `nss-myhostname` and
systemd-resolved do; if it does not, add the name the test prints to
`/etc/hosts`.

`E2E_SUBDOMAIN=1 pixi run e2e` runs the same checks with the Hub giving each
user's server a host name of its own (`c.JupyterHub.subdomain_host`,
`hub.localhost:18000`, and the Hub's proxy routing by `Host`). The Hub and the
router's `--hub-url` are then on `hub.localhost:18000`, the Hub's session cookie
being for that domain; the test first checks that the Hub API gives the server
a URL on its own host name. CI runs both modes.

Another account on the same machine can reach these loopback ports. The test
Hub therefore takes only a password made for that run, and the smoke test
sends its token only to a port this user holds (on macOS, which has no
`/proc/net/tcp`, the holder cannot be told), never on a command line.

## The publish address on macOS

The sandbox publishes on `127.H1.H2.1` (hashed from the uid). On Linux every
`127.0.0.0/8` address works out of the box; macOS only has `127.0.0.1` on
`lo0`. The harness therefore sets `N2SNASSISTANT_PUBLISH_ADDRESS=127.0.0.1`,
which both the extension and the fake launcher honour. To test the real
address on macOS instead:

```bash
addr="$(pixi run python -c 'from n2snassistant.publish import publish_address as p; print(p())')"
sudo ifconfig lo0 alias "$addr"
N2SNASSISTANT_PUBLISH_ADDRESS= pixi run e2e
```
