"""The router: a Tornado application started by JupyterHub as a managed
service (`c.JupyterHub.services`), serving the OpenCode web UI on host names
of its own (one per user, below --ui-url) and its own pages, OAuth callbacks and cookies on
another (--public-url), so that nothing OpenCode serves shares an origin with
them. The Hub gives it JUPYTERHUB_API_TOKEN, JUPYTERHUB_API_URL,
JUPYTERHUB_CLIENT_ID and JUPYTERHUB_OAUTH_CALLBACK_URL; everything else comes
from the command line or N2SNASSISTANT_* variables.

Example Hub configuration:

    c.JupyterHub.services = [{
        "name": "assistant",
        "command": ["n2snassistant-router",
                    "--port", "8443",
                    "--ui-url", "https://assistant-ui.example.org",
                    "--public-url", "https://assistant.example.org",
                    "--hub-url", "https://hub.example.org",
                    "--ssl-cert", "/path/to/host.crt",
                    "--ssl-key", "/path/to/host.key",
                    "--login-domain", "example.org",
                    "--spawn-options", '{"profile": "opencode"}'],
        "oauth_redirect_uri": "https://assistant.example.org/_assistant/oauth_callback",
        "oauth_client_allowed_scopes": [
            "access:services!service=assistant",
            "access:servers!user", "read:servers!user", "servers!user",
            "delete:servers!user",
        ],
    }]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import secrets
import ssl
import sys
import time
import urllib.parse
from dataclasses import dataclass, field

from jupyterhub.services.auth import HubOAuth
from tornado import web
from tornado.httpserver import HTTPServer
from tornado.log import access_log, app_log

from .. import __version__
from .connection_handlers import (
    Callback,
    Connect,
    ConnectionsPage,
    Disconnect,
    Exchange,
    OldGitHubPage,
    Refresh,
    Renew,
    Revoke,
)
from .connections import EntraConnection
from .github import GitHubApp
from .handlers import (
    TOUCH_FIX_PATH,
    UI_LABEL_LENGTH,
    AppHome,
    Enter,
    EntraCallback,
    Health,
    HubHome,
    Landing,
    Logout,
    NotHere,
    OAuthCallback,
    Open,
    OpenCode,
    Project,
    Reserved,
    ServerPage,
    ServiceWorker,
    SignIn,
    Status,
    TouchFix,
    UiHome,
)
from .hub import HubClient
from .icons import ICON_ROUTES
from .jira import JiraApp
from .logs import repeated_denial
from .pages import DEFAULT_TEMPLATE, StaticFiles
from .slack import SlackApp

# Seconds a request body may take to arrive.
BODY_TIMEOUT = 120
# The largest body read before a handler has checked who is asking: Tornado
# holds it in memory before prepare() runs. The web UI raises it per request
# after sign-in (OpenCode.hold_body); the router's own forms are far smaller.
UNCHECKED_BODY_MAX = 64 << 10


@dataclass
class Options:
    public_url: str
    ui_url: str
    hub_url: str
    hub_api_url: str
    proxy_url: str
    server_name: str = "oc"
    spawn_options: dict = field(default_factory=dict)
    signin: bool = True
    login_domain: str = ""
    signin_cache_seconds: int = 600
    validate_cert: bool = True
    page_template: str = DEFAULT_TEMPLATE


def _env(name: str, default: str | None = None) -> str | None:
    return os.environ.get("N2SNASSISTANT_" + name, default)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="n2snassistant-router", description=__doc__.split("\n\n")[0])
    # Reached through the load balancers.
    p.add_argument("--ip", default=_env("IP", "0.0.0.0"))  # noqa: S104
    p.add_argument("--port", type=int, default=int(_env("PORT", "8443")))
    p.add_argument(
        "--public-url",
        default=_env("PUBLIC_URL"),
        required=_env("PUBLIC_URL") is None,
        help="where browsers reach this service, e.g. https://assistant.example.org",
    )
    p.add_argument(
        "--ui-url",
        default=_env("UI_URL"),
        required=_env("UI_URL") is None,
        help="the OpenCode web UI's host name, e.g. https://assistant-ui.example.org: "
        "each user's web UI is on a name of their own below it (*.assistant-ui...)",
    )
    p.add_argument(
        "--hub-url",
        default=_env("HUB_URL"),
        required=_env("HUB_URL") is None,
        help="the Hub's public URL, for the OAuth redirects, e.g. https://hub.example.org",
    )
    p.add_argument(
        "--hub-api-url",
        default=_env("HUB_API_URL", os.environ.get("JUPYTERHUB_API_URL")),
        help="the Hub REST API (default: JUPYTERHUB_API_URL)",
    )
    p.add_argument(
        "--proxy-url",
        default=_env("PROXY_URL"),
        help="where the Hub proxy is reached for /user/... (default: --hub-url)",
    )
    p.add_argument(
        "--server-name", default=_env("SERVER_NAME", "oc"), help="the user's named server"
    )
    p.add_argument(
        "--spawn-options",
        default=_env("SPAWN_OPTIONS", "{}"),
        help='JSON passed when starting the server, e.g. {"profile": "opencode"}',
    )
    p.add_argument(
        "--no-signin",
        action="store_true",
        default=_env("SIGNIN", "1") == "0",
        help="do not require the Entra Assistant sign-in (API-key mode)",
    )
    p.add_argument(
        "--login-domain",
        default=_env("LOGIN_DOMAIN", ""),
        help="appended to the Hub user name for Entra's login_hint (user@domain); empty: no hint",
    )
    p.add_argument(
        "--github-client-id",
        default=_env("GITHUB_CLIENT_ID"),
        help="client ID of the GitHub App for the opt-in GitHub connection; its client "
        "secret is read from N2SNASSISTANT_GITHUB_CLIENT_SECRET (never a flag)",
    )
    p.add_argument("--github-url", default=_env("GITHUB_URL", "https://github.com"))
    p.add_argument("--github-api-url", default=_env("GITHUB_API_URL", "https://api.github.com"))
    p.add_argument(
        "--github-app-slug",
        default=_env("GITHUB_APP_SLUG", ""),
        help="the GitHub App's slug (github.com/apps/<slug>), for the Connections page's "
        "link to install the app on a personal account; empty: no link",
    )
    p.add_argument(
        "--jira-client-id",
        default=_env("JIRA_CLIENT_ID"),
        help="client ID of the Atlassian OAuth 2.0 (3LO) app for the opt-in Jira connection; "
        "its client secret is read from N2SNASSISTANT_JIRA_CLIENT_SECRET (never a flag)",
    )
    p.add_argument("--jira-auth-url", default=_env("JIRA_AUTH_URL", "https://auth.atlassian.com"))
    p.add_argument("--jira-api-url", default=_env("JIRA_API_URL", "https://api.atlassian.com"))
    p.add_argument(
        "--slack-client-id",
        default=_env("SLACK_CLIENT_ID"),
        help="client ID of the Slack app for the opt-in Slack connection (a read-only user "
        "token); its client secret, if Slack needs one, is read from "
        "N2SNASSISTANT_SLACK_CLIENT_SECRET (never a flag)",
    )
    p.add_argument(
        "--slack-enterprise-id",
        default=_env("SLACK_ENTERPRISE_ID"),
        help="the only Slack organization whose organization-wide tokens are accepted "
        "(an Enterprise ID, E...)",
    )
    p.add_argument("--slack-url", default=_env("SLACK_URL", "https://slack.com"))
    p.add_argument("--slack-api-url", default=_env("SLACK_API_URL", "https://slack.com/api"))
    p.add_argument(
        "--m365",
        action="store_true",
        default=_env("M365", "0") == "1",
        help="offer the opt-in Microsoft 365 connection (mail and calendar, read only). The "
        "user's token holder completes it with Entra itself, so the router needs no client "
        "ID or secret for it",
    )
    p.add_argument(
        "--page-template",
        default=_env("PAGE_TEMPLATE"),
        help="an HTML file for every page the router writes, with the markers %%TITLE%%, "
        "%%BODY%% and %%SCRIPT%% (default: a plain built-in page)",
    )
    p.add_argument(
        "--static-dir",
        default=_env("STATIC_DIR"),
        help="a directory served without sign-in at /_assistant/static/, for the files "
        "the page template uses",
    )
    p.add_argument("--ssl-cert", default=_env("SSL_CERT"))
    p.add_argument("--ssl-key", default=_env("SSL_KEY"))
    p.add_argument(
        "--no-validate-cert",
        action="store_true",
        default=_env("VALIDATE_CERT", "1") == "0",
        help="do not verify the Hub proxy's certificate (development only)",
    )
    p.add_argument(
        "--cookie-secret-file",
        default=_env("COOKIE_SECRET_FILE"),
        help="file with the secret for this service's own cookies and the users' web UI "
        "host names (default: random per start, so they change at every start)",
    )
    p.add_argument(
        "--max-body-mb",
        type=int,
        default=int(_env("MAX_BODY_MB", "16")),
        help="largest request body to the web UI (MiB), read only after sign-in; "
        "every other request body may be 64 KiB (UNCHECKED_BODY_MAX)",
    )
    p.add_argument("--debug", action="store_true", help="debug logging")
    return p.parse_args(argv)


def log_request(handler: web.RequestHandler) -> None:
    """Tornado's access log line without the query string, which holds OAuth
    codes and state (and a Hub token, for a WebSocket that sends one)."""
    status = handler.get_status()
    r = handler.request
    if status < 400 and r.path == "/_assistant/health":  # the balancer's check, every second
        return
    if status in (401, 403) and repeated_denial(r):
        return
    log = (
        access_log.info
        if status < 400
        else access_log.warning
        if status < 500
        else access_log.error
    )
    log("%d %s %s (%s) %.2fms", status, r.method, r.path, r.remote_ip, 1000.0 * r.request_time())


def make_app(args: argparse.Namespace) -> web.Application:
    options = Options(
        public_url=args.public_url.rstrip("/"),
        ui_url=args.ui_url.rstrip("/"),
        hub_url=args.hub_url.rstrip("/"),
        hub_api_url=args.hub_api_url,
        proxy_url=(args.proxy_url or args.hub_url).rstrip("/"),
        server_name=args.server_name,
        spawn_options=json.loads(args.spawn_options),
        signin=not args.no_signin,
        login_domain=args.login_domain,
        validate_cert=not args.no_validate_cert,
    )
    if args.page_template:
        with open(args.page_template, encoding="utf-8") as f:
            options.page_template = f.read()
    if args.cookie_secret_file:
        with open(args.cookie_secret_file, "rb") as f:
            cookie_secret = f.read().strip()
    else:
        cookie_secret = secrets.token_bytes(32)

    # The handlers use the class singleton (HubAuthenticated.hub_auth), so the
    # configured instance must be created through instance().
    hub_auth = HubOAuth.instance(
        api_url=options.hub_api_url,
        hub_host=options.hub_url,
        base_url="/",
        oauth_redirect_uri=options.public_url + "/_assistant/oauth_callback",
        cache_max_age=60,
        # No ?token= sign-in: a link could otherwise set this service's
        # cookie to another user's token.
        allow_token_in_url=False,
        # __Host- cookies (Secure, Path=/, no Domain): a sibling host name
        # cannot set this service's sign-in cookie (cookie tossing).
        cookie_host_prefix_enabled=options.public_url.startswith("https://"),
    )
    if not os.environ.get("JUPYTERHUB_API_TOKEN"):
        app_log.error("JUPYTERHUB_API_TOKEN is not set: start this service from JupyterHub")
        sys.exit(2)

    connections = {}
    callback = options.public_url + "/_assistant/{}/callback"
    if args.github_client_id:
        secret = os.environ.get("N2SNASSISTANT_GITHUB_CLIENT_SECRET")
        if not secret:
            app_log.error("--github-client-id needs N2SNASSISTANT_GITHUB_CLIENT_SECRET")
            sys.exit(2)
        connections["github"] = GitHubApp(
            args.github_client_id,
            secret,
            callback.format("github"),
            args.github_url,
            args.github_api_url,
            app_slug=args.github_app_slug,
        )
    if args.jira_client_id:
        secret = os.environ.get("N2SNASSISTANT_JIRA_CLIENT_SECRET")
        if not secret:
            app_log.error("--jira-client-id needs N2SNASSISTANT_JIRA_CLIENT_SECRET")
            sys.exit(2)
        connections["jira"] = JiraApp(
            args.jira_client_id,
            secret,
            callback.format("jira"),
            args.jira_auth_url,
            args.jira_api_url,
        )
    if args.slack_client_id:
        if not args.slack_enterprise_id:
            app_log.error("--slack-client-id needs --slack-enterprise-id")
            sys.exit(2)
        connections["slack"] = SlackApp(
            args.slack_client_id,
            # Optional: only if Slack wants it for a refresh (see slack.py).
            os.environ.get("N2SNASSISTANT_SLACK_CLIENT_SECRET", ""),
            args.slack_enterprise_id,
            callback.format("slack"),
            args.slack_url,
            args.slack_api_url,
        )

    if args.m365:
        connections["m365"] = EntraConnection(
            "m365",
            "Microsoft 365",
            "Read-only access to your own mail and calendar, and the calendars shared with "
            "you, through the NSLS-II Assistant Microsoft 365 app.",
        )

    hub = HubClient(
        options.hub_api_url,
        options.proxy_url,
        options.server_name,
        validate_cert=options.validate_cert,
    )
    static = (
        [(r"/_assistant/static/(.*)", StaticFiles, {"path": args.static_dir})]
        if args.static_dir
        else []
    )
    app = web.Application(
        [
            (r"/_assistant/health", Health),
            *static,
            (r"/_assistant/open", Open),
            (r"/_assistant/signin", SignIn),
            (r"/_assistant/project", Project),
            (r"/_assistant/server", ServerPage),
            (r"/_assistant/hub", HubHome),
            (r"/_assistant/oauth_callback", OAuthCallback),
            (r"/_assistant/callback", EntraCallback),
            (r"/_assistant/status", Status),
            (r"/_assistant/logout", Logout),
            (r"/_assistant/connections", ConnectionsPage),
            (r"/_assistant/github", OldGitHubPage),
            (r"/_assistant/([a-z0-9]+)/connect", Connect),
            (r"/_assistant/([a-z0-9]+)/callback", Callback),
            (r"/_assistant/([a-z0-9]+)/renew", Renew),
            (r"/_assistant/([a-z0-9]+)/disconnect", Disconnect),
            (r"/_assistant/app/?", AppHome),
            (r"/_assistant/app/project", Project),
            (r"/_assistant/app/server", ServerPage),
            (r"/_assistant/app/connections", ConnectionsPage),
            (r"/_assistant/app/([a-z0-9]+)/connect", Connect),
            (r"/_assistant/app/([a-z0-9]+)/renew", Renew),
            (r"/_assistant/app/([a-z0-9]+)/disconnect", Disconnect),
            (r"/_assistant/([a-z0-9]+)/exchange", Exchange),
            (r"/_assistant/([a-z0-9]+)/refresh", Refresh),
            (r"/_assistant/([a-z0-9]+)/revoke", Revoke),
            (r"/_assistant/.*", Reserved),
            (r"/sw.js", ServiceWorker),
            *ICON_ROUTES,
            (r"/(.*)", Landing),
        ],
        hub_auth=hub_auth,
        hub=hub,
        connections=connections,
        broker_calls={},
        broker_revokes={},
        broker_validating=0,
        assistant=options,
        signin_cache={},
        cookie_secret=cookie_secret,
        xsrf_cookies=False,
        log_function=log_request,
        tickets={},
        sessions={},
        signed_out={},
        signin_again={},
        open_requests={},
        max_body_size=args.max_body_mb << 20,
        bodies_held={},
        started=time.time(),
        # A browser WebSocket that has silently gone is closed, and its slot
        # and buffers freed (WEBSOCKETS_PER_USER, proxy.PENDING_MAX).
        # (Tornado uses at most the interval as the timeout.)
        websocket_ping_interval=30,
        websocket_ping_timeout=30,
    )
    ui_host = re.escape(urllib.parse.urlsplit(options.ui_url).hostname)
    # The --ui-url host name itself: no web UI (see UiHome). /sw.js removes
    # a worker an earlier version left registered here.
    app.add_handlers(
        ui_host + "$",
        [
            (r"/_assistant/health", Health),
            (r"/sw.js", ServiceWorker),
            *ICON_ROUTES,
            (r"/(.*)", UiHome),
        ],
    )
    # Each user's own web UI host name (handlers.ui_label): the ticket
    # hand-off, then OpenCode and nothing else.
    app.add_handlers(
        rf"[a-z2-7]{{{UI_LABEL_LENGTH}}}\.{ui_host}$",
        [
            # The balancers check each host name with its own Host header.
            (r"/_assistant/health", Health),
            (r"/_assistant/enter", Enter),
            (re.escape(TOUCH_FIX_PATH), TouchFix),
            (r"/_assistant/.*", Reserved),
            (r"/sw.js", ServiceWorker),
            *ICON_ROUTES,
            (r"/(.*)", OpenCode),
        ],
    )
    # Any other name below it (the wildcard DNS name and certificate cover
    # them): not the router's pages.
    app.add_handlers(rf".*\.{ui_host}$", [(r"/.*", NotHere)])
    return app


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    app = make_app(args)
    ssl_ctx = None
    if args.ssl_cert:
        ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_ctx.load_cert_chain(args.ssl_cert, args.ssl_key)
    server = HTTPServer(
        app,
        ssl_options=ssl_ctx,
        # Behind the load balancers, which set the forwarded headers.
        xheaders=True,
        max_body_size=UNCHECKED_BODY_MAX,
        # A request body must arrive within this time: a slow sender cannot
        # hold its buffer open.
        body_timeout=BODY_TIMEOUT,
    )
    server.listen(args.port, address=args.ip)
    app_log.info(
        "n2snassistant-router %s on %s:%s (%s) -> hub %s, proxy %s, server %r, sign-in %s",
        __version__,
        args.ip,
        args.port,
        "https" if ssl_ctx else "http",
        app.settings["assistant"].hub_url,
        app.settings["assistant"].proxy_url,
        app.settings["assistant"].server_name,
        "on" if app.settings["assistant"].signin else "off",
    )
    asyncio.get_event_loop().run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
