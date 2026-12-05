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
c.JupyterHub.cleanup_servers = True

c.JupyterHub.authenticator_class = "dummy"
c.Authenticator.allow_all = True

c.JupyterHub.spawner_class = "simple"
c.SimpleLocalProcessSpawner.home_dir_template = os.path.join(run, "home", "{username}")
c.Spawner.cmd = [os.path.join(os.path.dirname(sys.executable), "jupyterhub-singleuser")]
c.Spawner.default_url = "/lab"
c.Spawner.http_timeout = 60
c.Spawner.environment = {
    # The single-user server reads the extension's settings from here.
    "JUPYTER_CONFIG_PATH": os.path.join(here, "e2e_server_config"),
    "N2SNASSISTANT_PUBLISH_ADDRESS": os.environ.get("N2SNASSISTANT_PUBLISH_ADDRESS", "127.0.0.1"),
    "E2E_RUN_DIR": run,
    "E2E_DEV_DIR": here,
}

# Who may use the assistant: users need access to the service. In production
# this is the place to limit the pilot to a group instead of every user.
c.JupyterHub.load_roles = [
    {"name": "user", "scopes": ["self", "access:services!service=assistant"]},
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
            "--hub-url",
            "http://127.0.0.1:18000",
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
        # The client secret is only ever in the router's environment. Slack gets none:
        # it is a public client (PKCE) and the router refreshes without a secret.
        "environment": {"N2SNASSISTANT_GITHUB_CLIENT_SECRET": "fake-gh-secret"},
        "oauth_redirect_uri": "http://127.0.0.1:8700/_assistant/oauth_callback",
        "oauth_no_confirm": True,
        "oauth_client_allowed_scopes": [
            "access:services!service=assistant",
            "access:servers!user",
            "read:servers!user",
            "servers!user",
        ],
    }
]
