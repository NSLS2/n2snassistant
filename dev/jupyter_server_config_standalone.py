# A bare jupyter_server (no Hub) with the extension and the fakes, for a quick
# check of the server extension alone. Used by dev/smoke_server.sh.
import os
import sys

here = os.path.dirname(__file__)
run = os.path.join(here, ".run", "standalone")

from jupyter_server.auth.identity import IdentityProvider, User  # noqa: E402


class FixedUser(IdentityProvider):
    """Token-authenticated requests are "jdoe" (a bare server would give every
    cookie-less request a fresh anonymous name), the account the fake Entra
    signs in as."""

    def generate_anonymous_user(self, handler):
        return User("jdoe")


c = get_config()  # noqa: F821
c.ServerApp.identity_provider_class = FixedUser
c.ServerApp.ip = "127.0.0.1"
c.ServerApp.port = int(os.environ.get("SMOKE_PORT", "8899"))
# That port or none: the smoke test checks who holds it before it sends the token.
c.ServerApp.port_retries = 0
c.ServerApp.open_browser = False
c.ServerApp.token = os.environ["SMOKE_TOKEN"]
c.ServerApp.root_dir = run
c.ServerApp.jpserver_extensions = {"n2snassistant": True}

c.AssistantServerExtension.launcher = [sys.executable, os.path.join(here, "fake_bwopencode2.py")]
c.AssistantServerExtension.opencode_cwd = os.path.join(run, "project")
c.AssistantServerExtension.creds_dir = os.path.join(run, "creds")
c.AssistantServerExtension.client_id = "fake-client"
c.AssistantServerExtension.user_domains = ["example.org"]
# macOS has no /proc/net/tcp to tell who listens on the port.
c.AssistantServerExtension.unverified_listener = sys.platform == "darwin"
c.AssistantServerExtension.authority = "http://127.0.0.1:8600/tenant"
c.AssistantServerExtension.scopes = {
    "aifapim": "api://gateway/access_as_user",
    "observability": "api://observability/access_as_user",
}
c.AssistantServerExtension.redirect_uri = "http://127.0.0.1:8700/_assistant/callback"
