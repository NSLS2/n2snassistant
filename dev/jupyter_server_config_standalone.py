# A bare jupyter_server (no Hub) with the extension and the fakes, for a quick
# check of the Saturn side alone. Used by dev/smoke_server.sh.
import os

here = os.path.dirname(__file__)
run = os.path.join(here, ".run", "standalone")

c = get_config()  # noqa: F821
c.ServerApp.ip = "127.0.0.1"
c.ServerApp.port = int(os.environ.get("SMOKE_PORT", "8899"))
c.ServerApp.open_browser = False
c.ServerApp.token = os.environ["SMOKE_TOKEN"]
c.ServerApp.root_dir = run
c.ServerApp.jpserver_extensions = {"n2snassistant": True}

c.AssistantServerExtension.launcher = ["python", os.path.join(here, "fake_bwopencode2.py")]
c.AssistantServerExtension.opencode_cwd = os.path.join(run, "project")
c.AssistantServerExtension.creds_dir = os.path.join(run, "creds")
c.AssistantServerExtension.client_id = "fake-client"
c.AssistantServerExtension.authority = "http://127.0.0.1:8600/tenant"
c.AssistantServerExtension.scopes = {
    "aifapim": "api://gateway/access_as_user",
    "observability": "api://observability/access_as_user",
}
c.AssistantServerExtension.redirect_uri = "http://127.0.0.1:8700/_assistant/callback"
