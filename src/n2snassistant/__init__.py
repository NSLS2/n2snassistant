"""OpenCode in the browser through JupyterHub.

Two halves, one package:

- `n2snassistant.server`: a Jupyter server extension that runs next to the
  user's Jupyter server on a compute node. It starts the sandboxed OpenCode web
  server (`bwopencode2 --serve-headless`), proxies to it with the server's
  password, and keeps the user's Entra ID tokens for the NSLS-II APIs in a
  helper process that writes short-lived access-token files for the sandbox.
- `n2snassistant.router`: a JupyterHub-managed service on the Hub host that
  gives each user's OpenCode web UI a host name of their own, signs the user in with Hub
  OAuth, starts their named server when needed, and forwards HTTP, server-sent
  events and WebSockets to it through the Hub proxy with the user's own token.
"""

from importlib.metadata import version

# From the installed package's metadata (pyproject.toml), so a release changes
# only pyproject.toml and pixi.toml.
__version__ = version("n2snassistant")


def _jupyter_server_extension_points():
    from .server.app import AssistantServerExtension

    return [{"module": "n2snassistant.server.app", "app": AssistantServerExtension}]
