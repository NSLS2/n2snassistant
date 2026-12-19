# A local JupyterHub for the end-to-end harness (dev/run_e2e.sh): dummy
# password sign-in, single-user servers as local processes, the router as a
# Hub-managed service on port 8700, the extension in every single-user server,
# the fake launcher and the fake Entra.
import os
import sys

here = os.path.dirname(os.path.abspath(__file__))
run = os.path.join(here, ".run", "e2e")

c = get_config()  # noqa: F821

# Ports 8000/8001 are often taken on a developer machine (Docker, editors).
c.JupyterHub.bind_url = "http://127.0.0.1:18000"
c.JupyterHub.hub_ip = "127.0.0.1"
c.JupyterHub.hub_port = 18081
c.ConfigurableHTTPProxy.api_url = "http://127.0.0.1:18001"
c.JupyterHub.db_url = "sqlite:///" + os.path.join(run, "jupyterhub.sqlite")
c.JupyterHub.cookie_secret_file = os.path.join(run, "cookie_secret")
c.ConfigurableHTTPProxy.pid_file = os.path.join(run, "chp.pid")
c.JupyterHub.allow_named_servers = True
# E2E_SUBDOMAIN=1: each user's server on a host name of its own below the
# Hub's, routed by the proxy by Host (the Hub starts it with --host-routing).
# The Hub's session cookie is then for that domain, so the Hub is used by its
# name, as in production; it resolves to the loopback address.
hub_url = "http://127.0.0.1:18000"
if os.environ.get("E2E_SUBDOMAIN") == "1":
    hub_url = "http://hub.localhost:18000"
    c.JupyterHub.subdomain_host = hub_url
c.JupyterHub.cleanup_servers = True

c.JupyterHub.authenticator_class = "dummy"
c.Authenticator.allow_all = True
# A password of its own for every run (dev/run_e2e.sh): any user name signs in
# with it, nobody without it.
c.DummyAuthenticator.password = os.environ["E2E_HUB_PASSWORD"]

c.JupyterHub.spawner_class = "simple"
c.SimpleLocalProcessSpawner.home_dir_template = os.path.join(run, "home", "{username}")
c.Spawner.cmd = [os.path.join(os.path.dirname(sys.executable), "jupyterhub-singleuser")]
c.Spawner.default_url = "/lab"
c.Spawner.http_timeout = 60
# The Hub answers a start at once ("pending"), as on the cluster, where a
# start takes longer than the Hub's default wait of 10 seconds.
c.JupyterHub.tornado_settings = {"slow_spawn_timeout": 0}
c.Spawner.environment = {
    # The single-user server reads the extension's settings from here.
    "JUPYTER_CONFIG_PATH": os.path.join(here, "e2e_server_config"),
    "N2SNASSISTANT_PUBLISH_ADDRESS": os.environ.get("N2SNASSISTANT_PUBLISH_ADDRESS", "127.0.0.1"),
    "E2E_RUN_DIR": run,
    "E2E_DEV_DIR": here,
}

# Who may use the assistant. Here every user may reach the service (the page); the broker
# (the router's GitHub, Slack and Microsoft 365 token exchange, which holds the client
# secrets) takes only the Hub token of a server whose owner holds the custom scope below,
# which the role gives to the members of the group Assistant.User. In production the group
# comes from an Entra app role (the roles claim, with manage_groups); here jdoe is put in
# it, and e2eadmin may change it.
c.JupyterHub.custom_scopes = {
    "custom:n2snassistant:broker": {
        "description": "The assistant's token holder may use the router's broker",
    },
}
c.JupyterHub.load_roles = [
    {"name": "user", "scopes": ["self", "access:services!service=assistant"]},
    {
        "name": "assistant-user",
        "scopes": ["custom:n2snassistant:broker"],
        "groups": ["Assistant.User"],
    },
]
c.JupyterHub.load_groups = {"Assistant.User": {"users": ["jdoe"]}}
c.Authenticator.admin_users = {"e2eadmin"}
# The default scopes of a server's token, and the broker scope for those who hold it.
c.Spawner.server_token_scopes = [
    "users:activity!user",
    "access:servers!server",
    "custom:n2snassistant:broker",
]

c.JupyterHub.services = [
    {
        "name": "assistant",
        "command": [
            os.path.join(os.path.dirname(sys.executable), "n2snassistant-router"),
            "--port",
            "8700",
            "--ip",
            "127.0.0.1",
            "--public-url",
            "http://127.0.0.1:8700",
            # The web UI's host name: each user's web UI is on a name of their
            # own below it, served by the same router.
            "--ui-url",
            "http://localhost:8700",
            "--hub-url",
            hub_url,
            "--login-domain",
            "example.org",
            "--github-client-id",
            "fake-gh-client",
            "--github-url",
            "http://127.0.0.1:8610",
            "--github-api-url",
            "http://127.0.0.1:8610/api",
            "--slack-client-id",
            "fake-slack-client",
            "--slack-enterprise-id",
            "EFAKE",
            "--slack-url",
            "http://127.0.0.1:8620",
            "--slack-api-url",
            "http://127.0.0.1:8620/api",
            "--m365",
            "--page-template",
            os.path.join(os.path.dirname(__file__), "e2e_page", "template.html"),
            "--static-dir",
            os.path.join(os.path.dirname(__file__), "e2e_page"),
            "--debug",
        ],
        # The client secrets are only ever in the router's environment. Slack takes the
        # code without one (PKCE) but refuses a refresh without it for a web redirect, so
        # the fake Slack (--need-secret) wants it.
        "environment": {
            "N2SNASSISTANT_GITHUB_CLIENT_SECRET": "fake-gh-secret",
            "N2SNASSISTANT_SLACK_CLIENT_SECRET": "fake-slack-secret",
        },
        "oauth_redirect_uri": "http://127.0.0.1:8700/_assistant/oauth_callback",
        "oauth_no_confirm": True,
        "oauth_client_allowed_scopes": [
            "access:services!service=assistant",
            "access:servers!user",
            "read:servers!user",
            "servers!user",
            # Delete on the Server page (as in production).
            "delete:servers!user",
        ],
    }
]
