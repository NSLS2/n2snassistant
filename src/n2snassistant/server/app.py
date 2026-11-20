"""The Jupyter server extension.

Configure it in `jupyter_server_config.py` (the file the Hub's single-user
servers read), for example:

    c.AssistantServerExtension.client_id = "<NSLS-II Assistant sign-in app id>"
    c.AssistantServerExtension.scopes = {
        "aifapim": "api://<gateway app id>/access_as_user",
        "observability": "api://f29e2c47-ff24-40f8-be72-67e54b224234/access_as_user",
    }
    c.AssistantServerExtension.redirect_uri = "https://assistant-dev.nsls2.bnl.gov/_assistant/callback"
    c.AssistantServerExtension.creds_dir = "/run/nsls2/{uid}/{job}/creds"

Handlers (under the server's base_url, `/user/<name>/<server>/`):

    /opencode/...        the OpenCode web UI (proxied, Basic auth added)
    /assistant/...       sign-in and status JSON APIs for the router
"""

from __future__ import annotations

import os
import shlex

from jupyter_server.extension.application import ExtensionApp
from traitlets import Bool, Dict, Int, List, Unicode, default

from .auth import AuthFinishHandler, AuthLogoutHandler, AuthStartHandler, StatusHandler
from .holder import DEFAULT_AUTHORITY
from .holder_client import TokenHolderClient
from .opencode import OpenCodeProxyHandler


class AssistantServerExtension(ExtensionApp):
    name = "n2snassistant"
    load_other_extensions = True

    # -- Entra ----------------------------------------------------------------
    authority = Unicode(
        DEFAULT_AUTHORITY,
        help="Entra authority (https://login.microsoftonline.com/<tenant>).",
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
        "refresh token. Also the token the aifapim-entra plugin is pointed at.",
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

    # -- token files ----------------------------------------------------------
    creds_dir = Unicode(
        "/run/nsls2/{uid}/{job}/creds",
        help="Where access-token files are written. {uid}, {user} and {job} are "
        "expanded; {job} is the Slurm job id (SLURM_JOB_ID), or 'nojob'. Must be "
        "private to the user and have no world-writable ancestor, or bwopencode2 "
        "refuses to mount the tokens. The Slurm prolog makes /run/nsls2/<uid>/<job>.",
    ).tag(config=True)

    # -- OpenCode -------------------------------------------------------------
    launcher = List(
        Unicode(),
        default_value=["bwopencode2"],
        help="The sandbox launcher command; --serve-headless and the port are appended.",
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
        help="Ports to choose from (LO-HI) on the user's publish address. Kept apart from "
        "bwopencode2's ssh range (24700-24709) and below the kernel's ephemeral range.",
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
        self.creds_dir = self._expand(self.creds_dir)
        self.opencode_cwd = self._expand(self.opencode_cwd)
        launcher_env = os.environ.get("N2SNASSISTANT_LAUNCHER")
        if launcher_env:
            self.launcher = shlex.split(launcher_env)
        self.holder = TokenHolderClient(
            {
                "authority": self.authority,
                "client_id": self.client_id,
                "scopes": dict(self.scopes),
                "signin_api": self.signin_api,
                "redirect_uri": self.redirect_uri,
                "creds_dir": self.creds_dir,
                "min_ttl": self.min_ttl,
                "refresh_interval": self.refresh_interval,
                "verify_claim": self.verify_claim,
            },
            log=self.log,
        )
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
                ("/assistant/status", StatusHandler, api),
            ]
        )

    async def stop_extension(self):
        self.holder.stop()
        proc = self.opencode_state.get("proc")
        if proc is not None and hasattr(proc, "kill"):
            try:
                await proc.kill()
            except Exception as e:  # noqa: BLE001
                self.log.warning("stopping opencode: %s", e)
