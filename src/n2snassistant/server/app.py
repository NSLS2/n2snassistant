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
    c.AssistantServerExtension.user_domains = ["example.org"]
    c.AssistantServerExtension.usage_url = "https://gateway.example.org/usage/me"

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
    ConnectionHandler,
    ProjectHandler,
    StatusHandler,
    UsageHandler,
)
from .holder import proxy_shown
from .holder_client import TokenHolderClient
from .opencode import OpenCodeProxyHandler
from .settings import real_home_path, start_profile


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
        help="Id-token claim that must be the Hub user name at one of user_domains.",
    ).tag(config=True)
    user_domains = List(
        Unicode(),
        help="Domains (the part after the @) an Entra name may have: the claim "
        "must be <Hub user name>@<one of these>. Required with client_id.",
    ).tag(config=True)
    min_ttl = Int(30 * 60, help="Refresh a token when less than this many seconds remain.").tag(
        config=True
    )
    refresh_interval = Int(15 * 60, help="Seconds between refresh passes.").tag(config=True)
    usage_url = Unicode(
        "",
        help="The AI gateway's usage address (https://<gateway>/usage/me), asked with the "
        "signin_api token for the Server page. Empty: no usage is shown.",
    ).tag(config=True)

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
    # -- Jira -----------------------------------------------------------------
    jira_client_id = Unicode(
        "",
        help="Client ID of the Atlassian OAuth 2.0 (3LO) app behind the opt-in Jira "
        "connection (the router holds its client secret). Empty disables it. The token "
        "file is <creds_dir>/jira/token.",
    ).tag(config=True)
    jira_auth_url = Unicode(
        "https://auth.atlassian.com",
        help="Atlassian's sign-in address, where the browser is sent to authorize "
        "(the Government Cloud has its own).",
    ).tag(config=True)
    jira_audience = Unicode(
        "api.atlassian.com",
        help="The `audience` of the authorization request: the API host of the same cloud.",
    ).tag(config=True)
    jira_scopes = List(
        Unicode(),
        default_value=[
            "read:jira-work",
            "read:jira-user",
            "write:jira-work",
            "offline_access",
        ],
        help="The scopes requested at the Jira sign-in. They must be added to the "
        "Atlassian app; offline_access gives the refresh token.",
    ).tag(config=True)
    # -- Slack ----------------------------------------------------------------
    slack_client_id = Unicode(
        "",
        help="Client ID of the Slack app behind the opt-in Slack connection (a read-only "
        "user token). Empty disables it. The token file is <creds_dir>/slack/token.",
    ).tag(config=True)
    slack_url = Unicode(
        "https://slack.com",
        help="Slack's web address, where the browser is sent to authorize.",
    ).tag(config=True)
    slack_org_id = Unicode(
        "",
        help="The Slack Enterprise organization (E...) to authorize against, so Slack offers "
        "an organization-wide install (a hint; the router refuses a token for any other "
        "organization, or for a single workspace).",
    ).tag(config=True)
    slack_user_scopes = List(
        Unicode(),
        default_value=[
            "channels:read",
            "channels:history",
            "groups:read",
            "groups:history",
            "users:read",
            "users:read.email",
            "search:read",
            "canvases:read",
            "lists:read",
            "files:read",
            "usergroups:read",
            "pins:read",
            "bookmarks:read",
            "reactions:read",
        ],
        help="The user scopes requested at the Slack sign-in: read only, no direct-message "
        "scope (the same list as the Slack app's manifest).",
    ).tag(config=True)
    # -- Microsoft 365 --------------------------------------------------------
    m365_client_id = Unicode(
        "",
        help="Client ID of the public Entra app behind the opt-in Microsoft 365 connection "
        "(mail and calendar, read only; no secret, so the router is not involved). It is a "
        "different app from client_id, so the sign-in refresh token cannot get a mail token. "
        "Empty disables it. The token file is <creds_dir>/m365/token.",
    ).tag(config=True)
    m365_scopes = List(
        Unicode(),
        default_value=["User.Read", "Mail.Read", "Calendars.Read", "Calendars.Read.Shared"],
        help="The delegated Microsoft Graph scopes requested, and the only ones a token may "
        "carry (read only; the same list as the Entra app's permissions).",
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
        help="Directory the sandbox starts in (bound read-write) without a usable profile.",
    ).tag(config=True)
    opencode_profile = Unicode(
        "", help="The user's profile the sandbox starts with (set at start)."
    )
    cwd_note = Unicode("", help="Why the user's settings gave no profile (set at start).")
    site_cwd = Unicode("", help="The site's default directory, expanded (set at start).")
    opencode_versions_dir = Unicode(
        "",
        help='Directory holding the OpenCode builds a user may pick with "opencode" in '
        "their settings file (one directory per version, each an npm project with "
        "@opencode/cli, passed to the launcher as --opencode2-dir). Empty: the setting "
        "is off and the launcher's default build is used.",
    ).tag(config=True)
    opencode_port = Int(0, help="Fixed port for the web server; 0 picks one from the range.").tag(
        config=True
    )
    opencode_port_range = Unicode(
        "24800-24899",
        help="Ports to choose from (LO-HI) on the user's publish address. Keep it apart "
        "from the launcher's own --serve range and below the kernel's ephemeral range. "
        "When every one is taken, the kernel picks a port.",
    ).tag(config=True)
    unverified_listener = Bool(
        False,
        help="Send the web server's password even where the owner of the listening "
        "port cannot be told (systems without /proc/net/tcp, such as macOS). For "
        "development on a single-user machine only.",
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

    @property
    def _connections_on(self) -> bool:
        return bool(
            self.github_client_id
            or self.slack_client_id
            or self.jira_client_id
            or self.m365_client_id
        )

    def _expand(self, value: str) -> str:
        return os.path.expanduser(
            value.format(
                uid=os.getuid(),
                user=os.environ.get("USER", str(os.getuid())),
                job=os.environ.get("SLURM_JOB_ID", "nojob"),
            )
        )

    def initialize_settings(self):
        if self.require_signin and not self.client_id:
            raise ValueError(
                "AssistantServerExtension: require_signin needs client_id (the sign-in)"
            )
        if self.client_id and not (
            self.authority and self.creds_dir and self.redirect_uri and self.user_domains
        ):
            raise ValueError(
                "AssistantServerExtension: authority, creds_dir, redirect_uri and "
                "user_domains are required when client_id is set"
            )
        self.creds_dir = self._expand(self.creds_dir) if self.creds_dir else ""
        # Absolute: the launch module changes directory before the launcher
        # reads --opencode2-dir.
        if self.opencode_versions_dir:
            self.opencode_versions_dir = os.path.abspath(self._expand(self.opencode_versions_dir))
        # Not resolved below the home: the launch module refuses to start in
        # it while it is reached through a symlink (one could have been put
        # there by an earlier sandbox that can write its parent).
        self.site_cwd = str(real_home_path(self._expand(self.opencode_cwd)))
        profile, self.cwd_note = start_profile(self.site_cwd)
        if profile:
            self.opencode_cwd, self.opencode_profile = profile.path, profile.name
        else:
            self.opencode_cwd = self.site_cwd
        if self.cwd_note:
            self.log.warning("n2snassistant: %s; using %s", self.cwd_note, self.opencode_cwd)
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
        if proxy_shown():
            self.log.info("n2snassistant: Entra requests go through %s", proxy_shown())
        self.holder = None
        if self._connections_on and not self.client_id:
            raise ValueError(
                "AssistantServerExtension: github_client_id, slack_client_id, jira_client_id "
                "and m365_client_id need client_id"
            )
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
                "user_domains": list(self.user_domains),
                "usage_url": self.usage_url,
            }
            providers = {}
            parsed = urllib.parse.urlparse(self.redirect_uri)
            router = f"{parsed.scheme}://{parsed.netloc}/_assistant"
            if self.github_client_id:
                providers["github"] = {
                    "client_id": self.github_client_id,
                    "authorize_url": self.github_url.rstrip("/") + "/login/oauth/authorize",
                    "redirect_uri": router + "/github/callback",
                }
            if self.slack_client_id:
                providers["slack"] = {
                    "client_id": self.slack_client_id,
                    "authorize_url": self.slack_url.rstrip("/") + "/oauth/v2/authorize",
                    "redirect_uri": router + "/slack/callback",
                    "query": {
                        "user_scope": ",".join(self.slack_user_scopes),
                        **({"team": self.slack_org_id} if self.slack_org_id else {}),
                    },
                }
            if self.jira_client_id:
                providers["jira"] = {
                    "client_id": self.jira_client_id,
                    "authorize_url": self.jira_auth_url.rstrip("/") + "/authorize",
                    "redirect_uri": router + "/jira/callback",
                    "query": {
                        "audience": self.jira_audience,
                        "scope": " ".join(self.jira_scopes),
                        "response_type": "code",
                        "prompt": "consent",
                    },
                }
            if self.m365_client_id:
                providers["m365"] = {
                    "kind": "entra",
                    "client_id": self.m365_client_id,
                    "redirect_uri": router + "/m365/callback",
                    "scope": " ".join(self.m365_scopes),
                }
            if providers:
                settings["connections"] = {
                    "broker_url": router,
                    # The router checks it with the Hub: it names this server's user.
                    "hub_token": os.environ["JUPYTERHUB_API_TOKEN"],
                    "providers": providers,
                }
            self.holder = TokenHolderClient(settings, log=self.log)
        self.opencode_state = {}
        self.log.info(
            "n2snassistant: creds_dir=%s cwd=%s profile=%s launcher=%s signin=%s",
            self.creds_dir,
            self.opencode_cwd,
            self.opencode_profile or "-",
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
                (
                    r"/assistant/connections/([a-z0-9]+)/(start|finish|refresh|logout)",
                    ConnectionHandler,
                    api,
                ),
                ("/assistant/status", StatusHandler, api),
                ("/assistant/usage", UsageHandler, api),
                ("/assistant/project", ProjectHandler, api),
            ]
        )

    async def stop_extension(self):
        if self.holder is not None:
            if self._connections_on and self.holder.alive:
                # Revoke the connections' tokens with the job (best effort).
                try:
                    await asyncio.wait_for(self.holder.call("logout"), 25)
                except Exception as e:  # noqa: BLE001
                    self.log.warning("revoking the connections at stop failed: %s", e)
            self.holder.stop()
        proc = self.opencode_state.get("proc")
        if proc is not None and hasattr(proc, "kill"):
            try:
                await proc.kill()
            except Exception as e:  # noqa: BLE001
                self.log.warning("stopping opencode: %s", e)
