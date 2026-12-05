import json
from types import SimpleNamespace

from n2snassistant.router.connection_handlers import ConnectionsPage
from n2snassistant.router.handlers import STARTING_SCRIPT
from n2snassistant.router.pages import (
    DEFAULT_TEMPLATE,
    QUOTES,
    STARTING_BODY,
    landing_public,
    landing_user,
    render,
)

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


def row(project):
    return landing_user("j", "running", {"project_dir": project}, {})


def test_one_directory_is_plain_text_and_a_refused_note_is_shown():
    html = row({"path": "~/assistant", "note": "", "choices": []})
    assert (
        '<th>Project directory</th><td><div class="project">~/assistant</div></td>' in html
        and "<select" not in html
    )
    bad = row(
        {
            "path": "~/assistant",
            "note": "",
            "choices": [{"path": "~/.ssh", "refused": "inside a dot-directory <x>"}],
        }
    )
    assert "~/.ssh was refused: inside a dot-directory &lt;x&gt;" in bad and "<select" not in bad


def test_several_directories_offer_a_switch_with_the_current_one_selected():
    html = row(
        {
            "path": "~/Projects",
            "note": "",
            "choices": [
                {"path": "~/assistant", "refused": ""},
                {"path": "~/Projects", "refused": ""},
            ],
        }
    )
    assert 'action="/_assistant/project"' in html and 'name="path"' in html
    assert "<option>~/assistant</option>" in html
    assert "<option selected>~/Projects</option>" in html and "stops OpenCode" in html


def test_a_current_directory_outside_the_list_is_offered_too():
    html = row(
        {"path": "~/assistant", "note": "", "choices": [{"path": "~/Projects", "refused": ""}]}
    )
    assert "<option selected>~/assistant</option>" in html and "<option>~/Projects</option>" in html


def test_the_waiting_page_has_the_turtle_the_beam_the_sparkles_and_no_counter():
    assert (
        'class="turtle"' in STARTING_BODY
        and "/icons/prod/web-app-manifest-512x512.png" in STARTING_BODY
    )
    assert STARTING_BODY.count("<path d=") == 16 and STARTING_BODY.count('class="spark') == 2
    assert 'role="status"' in STARTING_BODY and 'aria-hidden="true"' in STARTING_BODY
    assert "State:" not in STARTING_BODY and "State:" not in STARTING_SCRIPT


def test_the_script_has_the_quotes_and_the_status_texts_and_the_built_in_page_has_the_style():
    assert len(QUOTES) == 5 and json.dumps(QUOTES) in STARTING_SCRIPT
    assert "%QUOTES%" not in STARTING_SCRIPT
    assert (
        "Waiting for a place on the cluster" in STARTING_SCRIPT
        and "Almost ready" in STARTING_SCRIPT
    )
    assert "prefers-reduced-motion" in DEFAULT_TEMPLATE and "@keyframes lap" in DEFAULT_TEMPLATE
