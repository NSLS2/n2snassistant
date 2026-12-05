from types import SimpleNamespace

from n2snassistant.router.connection_handlers import ConnectionsPage
from n2snassistant.router.pages import DEFAULT_TEMPLATE, landing_public, landing_user, render

PROVIDERS = {
    "github": SimpleNamespace(name="github", title="GitHub", description="Read your repos."),
    "m365": SimpleNamespace(name="m365", title="Microsoft 365", description="Mail."),
}


def test_every_marker_is_filled_once_and_the_body_is_not_searched_again():
    out = render("<t>%%TITLE%%</t>|%%BODY%%|%%SCRIPT%%", "A & B", "<p>%%SCRIPT%%</p>", "<s/>")
    assert out == "<t>A &amp; B</t>|<p>%%SCRIPT%%</p>|<s/>"


def test_the_built_in_template_has_the_markers_and_the_icons():
    out = render(DEFAULT_TEMPLATE, "Title", "<p>body</p>")
    assert "%%" not in out and "<h1>Title</h1><p>body</p>" in out and "/icons/prod/" in out


def test_the_public_landing_page_names_the_connections_and_offers_sign_in():
    html = landing_public(PROVIDERS)
    assert "GitHub and Microsoft 365" in html and 'href="/_assistant/open"' in html
    assert "connections" not in landing_public({}).lower()


def test_a_stopped_server_says_so_and_offers_connections():
    html = landing_user("jdoe", "stopped", {}, PROVIDERS)
    assert "Stopped" in html and "Connections" in html and "Assistant sign-in" not in html


def test_a_running_server_shows_the_sign_in_but_not_the_connections():
    status = {
        "signin_required": True,
        "signed_in": True,
        "account": {"username": "jdoe@bnl.gov"},
        "connections": {"github": {"connected": True, "login": "<jdoe>"}},
    }
    html = landing_user("jdoe", "running", status, PROVIDERS)
    assert "Signed in as jdoe@bnl.gov" in html
    assert "GitHub" not in html and "Connected as" not in html


def test_a_connection_panel_has_one_button_per_action():
    connected = ConnectionsPage.section(PROVIDERS["github"], {"connected": True, "login": "x"})
    assert (
        "Renew now" in connected and "Disconnect" in connected and "Connect GitHub" not in connected
    )
    assert "Connect GitHub" in ConnectionsPage.section(PROVIDERS["github"], {})


def test_the_landing_page_shows_the_project_directory_and_why_a_setting_was_refused():
    ok = {"project_dir": {"path": "~/Projects", "note": ""}}
    assert "<th>Project directory</th><td>~/Projects</td>" in landing_user("j", "running", ok, {})
    bad = {"project_dir": {"path": "~/assistant", "note": "cwd ~/.ssh was refused: <x>"}}
    html = landing_user("j", "running", bad, {})
    assert "~/assistant<br><small>cwd ~/.ssh was refused: &lt;x&gt;</small>" in html
