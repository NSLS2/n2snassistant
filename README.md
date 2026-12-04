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

## Sessions, sign-ins and job restarts

- Each visit to the host name is one Hub OAuth sign-in (silent when the
  browser already has a Hub session) and, when the server reports it is not
  signed in, one Entra sign-in with `prompt=none` (silent while the Entra
  session from the Hub login lasts; one prompt otherwise). The router asks
  the server again for every new server start, so a new batch job always
  gets a fresh sign-in; the refresh token lives only in that job's holder
  process and is gone with it.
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

## Configuration

The router is started by the Hub (`c.JupyterHub.services`); see the docstring
of `n2snassistant.router.app`. The extension is enabled by installing the
package and configured in `jupyter_server_config.py`; see the docstring of
`n2snassistant.server.app`. Both need, from the site: an Entra public client
with the API scopes pre-authorised, a per-job private directory for the token
files (a Slurm prolog, for example), and a launcher that understands
`--serve-headless`.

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
