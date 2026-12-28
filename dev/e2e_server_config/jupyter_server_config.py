# Read by the single-user servers of the e2e harness (JUPYTER_CONFIG_PATH).
import os
import sys

run = os.environ["E2E_RUN_DIR"]
dev = os.environ["E2E_DEV_DIR"]
user = os.environ.get("JUPYTERHUB_USER", "nobody")

c = get_config()  # noqa: F821
c.ServerApp.jpserver_extensions = {"n2snassistant": True}

c.AssistantServerExtension.launcher = [sys.executable, os.path.join(dev, "fake_bwopencode2.py")]
c.AssistantServerExtension.opencode_cwd = os.path.join(run, "home", user, "assistant")
c.AssistantServerExtension.creds_dir = os.path.join(run, "creds", user)
c.AssistantServerExtension.client_id = "fake-client"
c.AssistantServerExtension.user_domains = ["example.org"]
# macOS has no /proc/net/tcp to tell who listens on the port.
c.AssistantServerExtension.unverified_listener = sys.platform == "darwin"
c.AssistantServerExtension.authority = "http://127.0.0.1:8600/tenant"
c.AssistantServerExtension.scopes = {
    "aifapim": "api://gateway/access_as_user",
    "observability": "api://observability/access_as_user",
}
c.AssistantServerExtension.usage_url = "http://127.0.0.1:8600/usage/me"
c.AssistantServerExtension.redirect_uri = "http://127.0.0.1:8700/_assistant/callback"
c.AssistantServerExtension.github_client_id = "fake-gh-client"
c.AssistantServerExtension.github_url = "http://127.0.0.1:8610"
c.AssistantServerExtension.slack_client_id = "fake-slack-client"
c.AssistantServerExtension.slack_url = "http://127.0.0.1:8620"
c.AssistantServerExtension.slack_org_id = "EFAKE"
c.AssistantServerExtension.m365_client_id = "fake-m365-client"
# The holder looks at the connections' tokens often, so a short-lived one is refreshed in the test.
c.AssistantServerExtension.refresh_interval = 2
