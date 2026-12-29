import json
from types import SimpleNamespace

from tornado import web

from n2snassistant.router.connection_handlers import ConnectionsPage
from n2snassistant.router.connections import EntraConnection
from n2snassistant.router.github import GitHubApp
from n2snassistant.router.handlers import STARTING_SCRIPT, Base, SignIn
from n2snassistant.router.pages import (
    COPY_SCRIPT,
    DEFAULT_TEMPLATE,
    QUOTES,
    START_FORM_SCRIPT,
    STARTING_BODY,
    landing_public,
    landing_user,
    render,
)

PROVIDERS = {
    "github": SimpleNamespace(
        name="github", title="GitHub", description="Read your repos.", help=""
    ),
    "m365": SimpleNamespace(name="m365", title="Microsoft 365", description="Mail.", help=""),
}


def test_every_marker_is_filled_once_and_the_body_is_not_searched_again():
    out = render("<t>%%TITLE%%</t>|%%BODY%%|%%SCRIPT%%", "A & B", "<p>%%SCRIPT%%</p>", "<s/>")
    assert out == "<t>A &amp; B</t>|<p>%%SCRIPT%%</p>|<s/>"


def test_the_built_in_template_has_the_markers_and_the_icons():
    out = render(DEFAULT_TEMPLATE, "Title", "<p>body</p>")
    assert "%%" not in out and "<h1>Title</h1><p>body</p>" in out and "/icons/prod/" in out


def test_the_public_landing_page_is_one_line_and_sign_in():
    html = landing_public()
    # Sign in ends on the landing page (/_assistant/signin), not in the web UI.
    assert html == (
        "<p>OpenCode, an AI coding assistant, in your browser.</p>"
        '<div class="actions"><a class="button reversed" href="/_assistant/signin">'
        "Sign in</a></div>"
    )
    for gone in ("sandbox", "JupyterHub", "Entra", "connections", "Policy"):
        assert gone.lower() not in html.lower()


def test_a_stopped_server_says_so_and_offers_connections():
    html = landing_user("jdoe", "stopped", {}, PROVIDERS)
    assert "Stopped" in html and "Connections" in html and "Assistant sign-in" not in html


def test_open_starts_a_stopped_server_only_by_a_form_post():
    html = landing_user("jdoe", "stopped", {}, PROVIDERS)
    assert '<form class="starts" method="post" action="/_assistant/signin">' in html
    assert 'href="/_assistant/open"' not in html


def test_a_running_server_shows_the_sign_in_but_not_the_connections():
    status = {
        "signin_required": True,
        "signed_in": True,
        "account": {"username": "jdoe@example.org"},
        "connections": {"github": {"connected": True, "login": "<jdoe>"}},
    }
    html = landing_user("jdoe", "running", status, PROVIDERS)
    assert "Signed in as jdoe@example.org" in html
    assert "GitHub" not in html and "Connected as" not in html


def test_a_connection_panel_has_one_button_per_action():
    connected = ConnectionsPage.section(PROVIDERS["github"], {"connected": True, "login": "x"})
    assert (
        "Renew now" in connected and "Disconnect" in connected and "Connect GitHub" not in connected
    )
    assert "Connect GitHub" in ConnectionsPage.section(PROVIDERS["github"], {})


def test_a_microsoft_365_panel_renders_without_help():
    m365 = EntraConnection("m365", "Microsoft 365", "Mail.")
    assert "Connect Microsoft 365" in ConnectionsPage.section(m365, {})


def test_the_github_panel_links_to_installing_the_app_only_with_a_slug():
    plain = GitHubApp("id", "fake-gh-secret", "https://assistant.example.org/cb")
    assert plain.help == ""
    app = GitHubApp(
        "id",
        "fake-gh-secret",
        "https://assistant.example.org/cb",
        url="https://git.example.org/",
        app_slug="example-assistant",
    )
    install = 'href="https://git.example.org/apps/example-assistant/installations/new"'
    settings = 'href="https://git.example.org/settings/installations"'
    for state in ({}, {"connected": True, "login": "jdoe"}):
        html = ConnectionsPage.section(app, state)
        assert install in html and settings in html
        assert "installations/new" not in ConnectionsPage.section(plain, state)


def row(project):
    return landing_user("j", "running", {"project_dir": project}, {})


def profile(name, path, refused="", **extra):
    return {"name": name, "path": path, "refused": refused, **extra}


def test_a_server_from_before_profiles_shows_its_directory_and_no_switch():
    # What a 0.0.20 server reports: no "profile", choices with a path and no name.
    html = row(
        {
            "path": "~/Projects",
            "note": "",
            "choices": [{"path": "~/Projects", "refused": ""}, {"path": "~/x", "refused": ""}],
        }
    )
    assert '<div class="project">~/Projects<small>Stop and start the OpenCode server' in html
    assert "<select" not in html
    assert "<details" not in html


def error_page(status, exc):
    shown = {}
    handler = SimpleNamespace(_reason=web.httputil.responses.get(status, "Unknown"))
    handler.page = lambda title, body, code: shown.update(title=title, body=body, code=code)
    Base.write_error(handler, status, exc_info=(type(exc), exc, None))
    return shown


def test_an_unexpected_exception_gives_the_error_page_not_its_details():
    shown = error_page(500, KeyError("name"))
    assert shown["code"] == 500 and "Internal Server Error" in shown["body"]
    assert "name" not in shown["body"]


def test_an_http_error_shows_its_message_with_its_arguments():
    shown = error_page(400, web.HTTPError(400, "not %s", "allowed"))
    assert "not allowed" in shown["body"]
    assert "100%" in error_page(400, web.HTTPError(400, "100%"))["body"]


def test_a_signed_in_user_opens_the_assistant_from_the_landing_page():
    assert 'href="/_assistant/open"' in landing_user("j", "running", {}, {})


def test_without_profiles_the_default_is_still_offered_with_a_hint():
    html = row({"profile": "", "path": "~/assistant", "default_path": "~/assistant", "choices": []})
    assert '<select name="profile">' in html
    assert '<option value="default" selected>default (~/assistant)</option>' in html
    assert "Add profiles in ~/.config/n2snassistant.json." in html


def test_the_profile_help_is_shown_with_the_profile_row_only():
    html = row({"profile": "", "path": "~/assistant", "default_path": "~/assistant", "choices": []})
    assert '<details class="help"><summary>How to add or change profiles' in html
    assert "~/.config/n2snassistant.json" in html
    assert "<details" not in landing_user("jdoe", "stopped", {}, PROVIDERS)


def test_the_profile_help_has_the_example_and_a_json_check_in_copy_boxes():
    html = row({"profile": "", "path": "~/assistant", "default_path": "~/assistant", "choices": []})
    assert html.count('<div class="codebox"><pre class="copy">') == 2
    check = (
        "python3 -m json.tool ~/.config/n2snassistant.json &gt; /dev/null "
        '&amp;&amp; echo "valid JSON"'
    )
    assert check in html and "line and column" in html


def test_one_profile_still_offers_a_switch_to_the_default():
    html = row(
        {
            "profile": "projects",
            "path": "~/Projects",
            "default_path": "~/assistant",
            "choices": [profile("projects", "~/Projects")],
        }
    )
    assert '<option value="projects" selected>projects (~/Projects)</option>' in html
    assert '<option value="default">default (~/assistant)</option>' in html
    assert "Add profiles" not in html


def test_no_profile_shows_the_directory_and_a_refused_profile_is_noted():
    html = row({"profile": "", "path": "~/assistant", "note": "", "choices": []})
    assert (
        '<th>Profile</th><td><div class="project">~/assistant</div></td>' in html
        and "<select" not in html
    )
    bad = row(
        {
            "profile": "",
            "path": "~/assistant",
            "note": "",
            "choices": [profile("keys", "", "~/.ssh is inside a dot-directory <x>")],
        }
    )
    assert "Profile keys was refused: ~/.ssh is inside a dot-directory &lt;x&gt;" in bad
    assert "<select" not in bad


def test_one_profile_is_plain_text_without_its_mounts_and_ports():
    # An older server still sends the mounts and ports; the page leaves them out.
    html = row(
        {
            "profile": "xpd",
            "path": "~/xpd",
            "note": "",
            "choices": [
                profile(
                    "xpd",
                    "~/xpd",
                    ro=["~/reference", "~/a"],
                    rw=["~/s"],
                    publish=["8888", "9000:8000"],
                    host_port=["5432:15432"],
                )
            ],
        }
    )
    assert '<div class="project">xpd (~/xpd)' in html and "<select" not in html
    for gone in ("~/reference", "~/s", "8888", "5432", "Also mounted", "Ports"):
        assert gone not in html


def test_several_profiles_offer_a_switch_with_the_current_one_selected():
    html = row(
        {
            "profile": "projects",
            "path": "~/Projects",
            "note": "",
            "choices": [profile("assistant", "~/assistant"), profile("projects", "~/Projects")],
        }
    )
    assert 'action="/_assistant/project"' in html and 'name="profile"' in html
    assert '<option value="assistant">assistant (~/assistant)</option>' in html
    assert '<option value="projects" selected>projects (~/Projects)</option>' in html
    assert "stops OpenCode" in html


def test_a_current_profile_that_is_no_longer_usable_is_offered_too():
    html = row(
        {
            "profile": "old",
            "path": "~/assistant",
            "note": "",
            "choices": [profile("projects", "~/Projects")],
        }
    )
    assert '<option value="old" selected>old (~/assistant)</option>' in html
    assert '<option value="projects">projects (~/Projects)</option>' in html


def test_the_waiting_page_is_still_with_the_steps_and_no_counter():
    assert '<img class="starting-icon"' in STARTING_BODY
    assert [f'id="step-{n}"' in STARTING_BODY for n in ("start", "open")] == [True] * 2
    assert 'id="step-start" class="now" aria-current="step"' in STARTING_BODY
    assert 'role="status"' in STARTING_BODY and 'aria-hidden="true"' in STARTING_BODY
    assert "<svg" not in STARTING_BODY and "State:" not in STARTING_BODY
    assert "State:" not in STARTING_SCRIPT


def test_nothing_on_the_waiting_page_moves():
    for text in (DEFAULT_TEMPLATE, STARTING_SCRIPT):
        assert "@keyframes" not in text and "animation" not in text and "transition" not in text


def test_the_script_has_the_quotes_and_follows_the_steps():
    assert len(QUOTES) >= 5 and json.dumps(QUOTES) in STARTING_SCRIPT
    assert "%QUOTES%" not in STARTING_SCRIPT
    assert "at('open')" in STARTING_SCRIPT and "aria-current" in STARTING_SCRIPT
    assert "pending:stop" in STARTING_SCRIPT
    assert ".steps li.done" in DEFAULT_TEMPLATE


def test_only_the_forms_that_start_the_server_are_marked():
    assert 'class="starts"' not in landing_user("jdoe", "running", {}, PROVIDERS)
    shown = {}
    handler = SimpleNamespace(page=lambda title, body: shown.update(body=body))
    for make in (SignIn.start_page, SignIn.signed_out_page):
        make(handler)
        assert shown["body"].count('<form class="starts"') == 1


def page_script(refresh):
    out = {}
    handler = SimpleNamespace(
        callback_page=False,
        app_mode=False,
        scheme="",
        request=SimpleNamespace(path="/x", method="GET"),
        conf=SimpleNamespace(page_template=DEFAULT_TEMPLATE),
        set_status=lambda s: None,
        set_header=lambda k, v: None,
        finish=lambda html: out.update(html=html),
    )
    Base.page(handler, "t", "<p>x</p>", refresh=refresh)
    return out["html"]


def test_every_page_has_the_start_form_script_and_the_waiting_page_both():
    assert START_FORM_SCRIPT in page_script(False) and STARTING_SCRIPT not in page_script(False)
    assert START_FORM_SCRIPT in page_script(True) and STARTING_SCRIPT in page_script(True)
    for text in ("form.starts", "Starting OpenCode; this takes a few seconds.", "aria-live"):
        assert text in START_FORM_SCRIPT
    assert "e.persisted" in START_FORM_SCRIPT and "b.disabled = false" in START_FORM_SCRIPT


def test_the_form_script_also_says_when_a_server_is_stopping():
    for text in ("form.stops", "Stopping OpenCode", "Stopping OpenCode; this takes"):
        assert text in START_FORM_SCRIPT


def test_every_page_adds_copy_buttons_only_where_the_clipboard_works():
    assert COPY_SCRIPT in page_script(False) and COPY_SCRIPT in page_script(True)
    for text in ("pre.copy", "navigator.clipboard", "isSecureContext", "'Copied'"):
        assert text in COPY_SCRIPT
    # An icon in the box's corner, named for screen readers; not a page button.
    assert "b.className = 'copy-button'" in COPY_SCRIPT and "aria-label" in COPY_SCRIPT
