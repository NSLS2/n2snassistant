# n2snassistant

OpenCode in the browser through JupyterHub: the pieces that are not already
provided by JupyterHub, jupyter-server-proxy or the `bwopencode2` sandbox
launcher (NSLS2/n2snscripts).

## What is in here

| Module | Runs on | As | What it does |
| --- | --- | --- | --- |
| `n2snassistant.server` | a compute node, inside the user's Jupyter server (a Slurm job) | the user | Starts `bwopencode2 --serve-headless`, proxies `/opencode/` to it with the server's password, and keeps the user's Entra ID tokens for the NSLS-II APIs in a helper process that writes access-token files for the sandbox |
| `n2snassistant.router` | the Hub host, as a Hub-managed service | a service account | Gives the OpenCode web UI its own host name: Hub OAuth sign-in with user-limited scopes, starts the user's named server, forwards HTTP, server-sent events and WebSockets through the Hub proxy with the user's own token, and relays the Entra sign-in to the user's server |

The design is described in the two planning canvases (OpenCode in the browser
via JupyterHub on Saturn; Tokens for OpenCode on Saturn) and summarised in the
module docstrings.

## Request path

```text
browser -> HAProxy (assistant-dev.nsls2.bnl.gov:443)
        -> router (Hub host :8443, Hub OAuth)
        -> Hub proxy  /user/<name>/oc/opencode/<path>   (user's Hub token)
        -> user's Jupyter server on a compute node
             -> n2snassistant.server (adds Basic auth)
             -> bwopencode2 --serve-headless  (127.H1.H2.1:<port>, in the sandbox)
```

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
