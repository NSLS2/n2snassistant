"""The Jupyter server extension.

Configure it in `jupyter_server_config.py` (the file the Hub's single-user
servers read), for example:

    c.AssistantServerExtension.authority = "https://login.microsoftonline.com/<tenant id>"
    c.AssistantServerExtension.client_id = "<public client application id>"
    c.AssistantServerExtension.scopes = {
        "aifapim": "api://<gateway application id>/access_as_user",
        "observability": "api://<observability application id>/access_as_user",
    }
    c.AssistantServerExtension.redirect_uri = "https://assistant.example.org/_assistant/callback"
    c.AssistantServerExtension.creds_dir = "/run/example/{uid}/{job}/creds"

The sign-in is off until `client_id` is set; OpenCode then relies on whatever
its managed configuration provides (an API key).

Handlers (under the server's base_url, `/user/<name>/<server>/`):

    /opencode/...        the OpenCode web UI (proxied, Basic auth added)
    /assistant/...       sign-in and status JSON APIs for the router
"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import urllib.parse

from jupyter_server.extension.application import ExtensionApp
from traitlets import Bool, Dict, Int, List, Unicode, default

from .auth import (
    AuthFinishHandler,
    AuthLogoutHandler,
    AuthStartHandler,
    GitHubFinishHandler,
    GitHubLogoutHandler,
    GitHubStartHandler,
    StatusHandler,
)
from .holder_client import TokenHolderClient
from .opencode import OpenCodeProxyHandler


class AssistantServerExtension(ExtensionApp):
    name = "n2snassistant"
    load_other_extensions = True

    # -- Entra ----------------------------------------------------------------
    authority = Unicode(
        "",
        help="Entra authority, https://login.microsoftonline.com/<tenant id>. Required "
        "when client_id is set.",
    ).tag(config=True)
    client_id = Unicode(
        "",
        help="Application (client) id of the public client used for the sign-in. "
        "Empty disables the sign-in; OpenCode then relies on whatever the "
        "managed configuration provides (an API key).",
    ).tag(config=True)
    scopes = Dict(
        value_trait=Unicode(),
        key_trait=Unicode(),
        default_value={},
        help="API name -> delegated scope. The name is the directory under creds_dir "
        "(the layout n2c-token uses).",
    ).tag(config=True)
    signin_api = Unicode(
        "aifapim",
        help="The API whose scope is requested at sign-in; the others come from the "
        "refresh token. Its token file is also named in token_file_env for OpenCode.",
    ).tag(config=True)
    token_file_env = Unicode(
        "AIFAPIM_TOKEN_FILE",
        help="Environment variable, set for the launcher, naming the signin_api token "
        "file (read by the OpenCode plugin that sends it to the model gateway). "
        "Empty sets nothing.",
    ).tag(config=True)
    redirect_uri = Unicode(
        "",
        help="The redirect URI registered on the Entra app: the router's callback "
        "on the published host name.",
    ).tag(config=True)
    verify_claim = Unicode(
        "preferred_username",
        help="Id-token claim whose local part must equal the Hub user name.",
    ).tag(config=True)
    min_ttl = Int(30 * 60, help="Refresh a token when less than this many seconds remain.").tag(
        config=True
    )
    refresh_interval = Int(15 * 60, help="Seconds between refresh passes.").tag(config=True)

    # -- GitHub ---------------------------------------------------------------
    github_client_id = Unicode(
        "",
        help="Client ID of the GitHub App behind the opt-in GitHub connection (the "
        "router holds its client secret). Empty disables it. The token file is "
        "<creds_dir>/github/token; the router's address is taken from redirect_uri.",
    ).tag(config=True)
    github_url = Unicode(
        "https://github.com",
        help="GitHub's web address, where the browser is sent to authorize.",
    ).tag(config=True)
    # -- token files ----------------------------------------------------------
    creds_dir = Unicode(
        "",
        help="Where access-token files are written, for example "
        "/run/example/{uid}/{job}/creds. {uid}, {user} and {job} are expanded; {job} "
        "is the batch job id (SLURM_JOB_ID), or 'nojob'. Required when client_id is "
        "set. The directory and its ancestors must be private to the user (the "
        "sandbox launcher refuses tokens under a world-writable directory such as "
        "/tmp), so the site usually provides a per-job directory.",
    ).tag(config=True)

    # -- OpenCode -------------------------------------------------------------
    launcher = List(
        Unicode(),
        default_value=["bwopencode2"],
        help="The sandbox launcher command; --serve-headless and the port are appended. "
        "Give the full path: a batch job's PATH is not a login shell's and usually "
        "lacks the directory the launcher is installed in.",
    ).tag(config=True)
    opencode_cwd = Unicode(
        "~/assistant",
        help="Project directory the sandbox starts in (bound read-write).",
    ).tag(config=True)
    opencode_port = Int(0, help="Fixed port for the web server; 0 picks one from the range.").tag(
        config=True
    )
    opencode_port_range = Unicode(
        "24800-24899",
        help="Ports to choose from (LO-HI) on the user's publish address. Keep it apart "
        "from the launcher's own --serve range and below the kernel's ephemeral range.",
    ).tag(config=True)
    opencode_start_timeout = Int(90, help="Seconds to wait for the web server.").tag(config=True)
    require_signin = Bool(
        True,
        help="Whether the router must complete the Entra sign-in before showing OpenCode. "
        "False lets the pilot run on the managed API key.",
    ).tag(config=True)

    @default("require_signin")
    def _default_require_signin(self):
        return bool(self.client_id)

    def _expand(self, value: str) -> str:
        return os.path.expanduser(
            value.format(
                uid=os.getuid(),
                user=os.environ.get("USER", str(os.getuid())),
                job=os.environ.get("SLURM_JOB_ID", "nojob"),
            )
        )

    def initialize_settings(self):
        if self.client_id and not (self.authority and self.creds_dir and self.redirect_uri):
            raise ValueError(
                "AssistantServerExtension: authority, creds_dir and redirect_uri are "
                "required when client_id is set"
            )
        self.creds_dir = self._expand(self.creds_dir) if self.creds_dir else ""
        self.opencode_cwd = self._expand(self.opencode_cwd)
        launcher_env = os.environ.get("N2SNASSISTANT_LAUNCHER")
        if launcher_env:
            self.launcher = shlex.split(launcher_env)
        # Found now rather than at the first request, where execvp's
        # FileNotFoundError would only reach the log as a traceback.
        if self.launcher and shutil.which(self.launcher[0]) is None:
            self.log.error(
                "n2snassistant: launcher %r not found (PATH=%s); set "
                "AssistantServerExtension.launcher to its full path",
                self.launcher[0],
                os.environ.get("PATH", ""),
            )
        # The token holder inherits the proxy variables of this process: they
        # must name a proxy the node can reach, or every Entra request waits
        # for the timeout. Unset them for the server when there is none.
        for var in ("https_proxy", "HTTPS_PROXY"):
            if os.environ.get(var):
                self.log.info(
                    "n2snassistant: Entra requests go through %s=%s", var, os.environ[var]
                )
                break
        self.holder = None
        if self.github_client_id and not self.client_id:
            raise ValueError("AssistantServerExtension: github_client_id needs client_id")
        if self.client_id:
            settings = {
                "authority": self.authority,
                "client_id": self.client_id,
                "scopes": dict(self.scopes),
                "signin_api": self.signin_api,
                "redirect_uri": self.redirect_uri,
                "creds_dir": self.creds_dir,
                "min_ttl": self.min_ttl,
                "refresh_interval": self.refresh_interval,
                "verify_claim": self.verify_claim,
            }
            if self.github_client_id:
                parsed = urllib.parse.urlparse(self.redirect_uri)
                router = f"{parsed.scheme}://{parsed.netloc}/_assistant/github"
                settings["github"] = {
                    "client_id": self.github_client_id,
                    "authorize_url": self.github_url.rstrip("/") + "/login/oauth/authorize",
                    "redirect_uri": router + "/callback",
                    "broker_url": router,
                    # The router checks it with the Hub: it names this server's user.
                    "hub_token": os.environ["JUPYTERHUB_API_TOKEN"],
                }
            self.holder = TokenHolderClient(settings, log=self.log)
        self.opencode_state = {}
        self.log.info(
            "n2snassistant: creds_dir=%s cwd=%s launcher=%s signin=%s",
            self.creds_dir,
            self.opencode_cwd,
            " ".join(self.launcher),
            "on" if self.client_id else "off",
        )

    def initialize_handlers(self):
        # ExtensionApp prepends the server's base_url to every pattern.
        state = self.opencode_state
        api = {"config": self, "state": state}
        self.handlers.extend(
            [
                (r"/opencode(/.*|)", OpenCodeProxyHandler, {"state": state, "config": self}),
                ("/assistant/auth/start", AuthStartHandler, api),
                ("/assistant/auth/finish", AuthFinishHandler, api),
                ("/assistant/auth/logout", AuthLogoutHandler, api),
                ("/assistant/github/start", GitHubStartHandler, api),
                ("/assistant/github/finish", GitHubFinishHandler, api),
                ("/assistant/github/logout", GitHubLogoutHandler, api),
                ("/assistant/status", StatusHandler, api),
            ]
        )

    async def stop_extension(self):
        if self.holder is not None:
            if self.github_client_id and self.holder.alive:
                # Revoke the GitHub token with the job (best effort).
                try:
                    await asyncio.wait_for(self.holder.call("github_logout"), 20)
                except Exception as e:  # noqa: BLE001
                    self.log.warning("github revoke at stop failed: %s", e)
            self.holder.stop()
        proc = self.opencode_state.get("proc")
        if proc is not None and hasattr(proc, "kill"):
            try:
                await proc.kill()
            except Exception as e:  # noqa: BLE001
                self.log.warning("stopping opencode: %s", e)
