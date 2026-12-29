"""The app window's pages: /_assistant/app/ in the built-in template."""

from types import SimpleNamespace

import pytest

from n2snassistant.router.handlers import SCHEME_COOKIE, Base
from n2snassistant.router.pages import (
    APP_PAGES,
    APP_TEMPLATE,
    DEFAULT_TEMPLATE,
    app_links,
    app_nav,
    app_path,
    app_redirect,
    landing_user,
    render,
    theme_meta,
)


@pytest.mark.parametrize(
    ("url", "app"),
    [
        ("/", "/_assistant/app/"),
        ("/_assistant/server", "/_assistant/app/server"),
        ("/_assistant/connections", "/_assistant/app/connections"),
        ("/_assistant/project", "/_assistant/app/project"),
        ("/_assistant/github/connect", "/_assistant/app/github/connect"),
        ("/_assistant/m365/renew", "/_assistant/app/m365/renew"),
        ("/_assistant/jira/disconnect", "/_assistant/app/jira/disconnect"),
        ("/_assistant/open", "/_assistant/open"),
        ("/_assistant/signin", "/_assistant/signin"),
        ("/_assistant/logout", "/_assistant/logout"),
        ("/_assistant/github/callback", "/_assistant/github/callback"),
        ("/_assistant/github/exchange", "/_assistant/github/exchange"),
        ("/_assistant/hub", "/_assistant/hub"),
        ("/other", "/other"),
    ],
)
def test_only_the_pages_and_forms_with_an_app_version_move(url, app):
    assert app_path(url) == app


def test_links_and_form_actions_stay_in_the_app_and_text_is_left_alone():
    body = (
        '<a class="button" href="/">Home</a><a href=\'/_assistant/server\'>S</a>'
        '<form method="post" action="/_assistant/github/connect"></form>'
        '<a href="/_assistant/open">Open</a><a href="https://example.org/">x</a>'
        "<p>Go to /_assistant/server</p>"
    )
    out = app_links(body)
    assert 'href="/_assistant/app/"' in out and "href='/_assistant/app/server'" in out
    assert 'action="/_assistant/app/github/connect"' in out
    assert 'href="/_assistant/open"' in out and 'href="https://example.org/"' in out
    assert "<p>Go to /_assistant/server</p>" in out


def test_the_bar_marks_the_current_page_and_shows_connections_only_when_there_are_some():
    nav = app_nav("/_assistant/app/connections", True)
    assert nav.count("<a ") == 3
    assert 'href="/_assistant/app/connections" aria-current="page"' in nav
    home = app_nav("/_assistant/app", False)
    assert home.count("<a ") == 2 and "Connections" not in home
    assert 'href="/_assistant/app/" aria-current="page"' in home


def test_the_app_template_fills_every_marker_and_has_both_schemes():
    out = render(APP_TEMPLATE, "Server", "<p>b</p>", "<s/>", app_nav("/_assistant/app/", False))
    assert "%%" not in out and "<h1>Server</h1><p>b</p>" in out and "<s/>" in out
    assert "prefers-color-scheme: dark" in out and 'data-scheme="dark"' in out
    assert '<html lang="en"><head>' in out  # no scheme chosen: the system's


def test_a_chosen_scheme_is_on_the_page_and_in_the_title_bar_colour():
    dark = render(APP_TEMPLATE, "t", "", scheme="dark")
    assert '<html lang="en" data-scheme="dark">' in dark
    assert dark.count('name="theme-color"') == 1 and "#0b2e3b" in dark.split("<style>")[0]
    light = render(APP_TEMPLATE, "t", "", scheme="light")
    assert '<html lang="en" data-scheme="light">' in light
    assert light.count('name="theme-color"') == 1 and "#105c78" in light.split("<style>")[0]


def test_without_a_scheme_the_title_bar_follows_the_system():
    meta = theme_meta("")
    assert meta.count("<meta") == 2 and "(prefers-color-scheme: dark)" in meta
    assert theme_meta("sepia") == meta


def test_a_site_template_needs_none_of_the_new_markers():
    out = render(DEFAULT_TEMPLATE, "Title", "<p>body</p>", "<s/>", "<nav/>", "dark")
    assert "%%" not in out and "<nav/>" not in out and "data-scheme" not in out


def test_the_compact_start_page_has_no_profile_help_and_no_links_the_bar_has():
    status = {"project_dir": {"profile": "p", "path": "/home/jdoe/p", "choices": []}}
    full = landing_user("jdoe", "running", status, {"github": object()})
    compact = landing_user("jdoe", "running", status, {"github": object()}, compact=True)
    assert "<details" in full and "Signed in to JupyterHub" in full
    assert "/_assistant/connections" in full and "/_assistant/server" in full
    for gone in ("<details", "Signed in to JupyterHub", "connections", "/_assistant/server"):
        assert gone not in compact
    assert "/_assistant/open" in compact and "/_assistant/logout" in compact


def test_only_a_get_of_a_page_with_an_app_version_moves_into_the_app():
    assert set(APP_PAGES) == {"/", "/_assistant/server", "/_assistant/connections"}
    script = app_redirect("/_assistant/connections")
    assert 'location.replace("/_assistant/app/connections" + (scheme' in script
    assert 'new URLSearchParams(location.search).get("scheme")' in script
    assert '"?scheme=" + encodeURIComponent(scheme)' in script
    assert "display-mode" in script and "standalone" in script
    assert app_redirect("/_assistant/open") == ""


def test_the_page_is_hidden_in_the_app_colour_while_the_app_page_is_fetched():
    script = app_redirect("/_assistant/connections")
    assert script.index('style.visibility = "hidden"') < script.index("location.replace")
    assert '"#11181c" : "#f3f6f7"' in script and "prefers-color-scheme: dark" in script
    # a failed move shows the page again, with its own background
    assert 'style.visibility = ""' in script and "root.style.background = before" in script
    assert script.index("var before = root.style.background") < script.index(
        'style.visibility = "hidden"'
    )


EARLY = "<script>EARLY</script>"


def early(template: str) -> str:
    return render(template, "T", "", "<s/>", early=EARLY)


def test_the_redirect_script_comes_before_any_visible_markup():
    out = early(
        "<html><head><title>x</title></head><body class='x'><h1>%%TITLE%%</h1>%%SCRIPT%%</body>"
    )
    assert (
        out.index("<head>")
        < out.index("EARLY")
        < out.index("<title>")
        < out.index("<h1>")
        < out.index("<s/>")
    )
    assert early("<body class='x'><h1>%%TITLE%%</h1>").startswith("<body class='x'>" + EARLY)


@pytest.mark.parametrize(
    ("template", "before"),
    [
        ('<body data-label="a > b"><h1>%%TITLE%%</h1>', '<body data-label="a > b">'),
        ("<body data-label='a > b'><h1>%%TITLE%%</h1>", "<body data-label='a > b'>"),
        ("<HEAD lang=en><title>x</title>", "<HEAD lang=en>"),
        ("<header>h</header><body><h1>%%TITLE%%</h1>", "<header>h</header><body>"),
        ("<!DOCTYPE html>\n<h1>%%TITLE%%</h1>", "<!DOCTYPE html>"),
        ("<h1>%%TITLE%%</h1>", ""),
        (
            "<!-- e.g. <head>x</head> --><head><title>x</title>",
            "<!-- e.g. <head>x</head> --><head>",
        ),
        (
            "<script>var h = '<head>';</script><body><h1>%%TITLE%%</h1>",
            "<script>var h = '<head>';</script><body>",
        ),
        ("<style>/* <body> */</style><HEAD>", "<style>/* <body> */</style><HEAD>"),
    ],
)
def test_the_redirect_script_goes_after_the_whole_opening_tag_or_the_doctype(template, before):
    assert early(template).startswith(before + EARLY)


def test_a_normal_page_has_its_redirect_before_its_content_not_after_it():
    handler, out = fake("/_assistant/connections")
    Base.page(handler, "Connections", "<p>x</p>")
    html = out["html"]
    assert html.index("location.replace") < html.index("<h1>")


def test_the_saved_scheme_colours_the_blank_page_when_the_address_has_none():
    assert 'var pick = scheme === null ? "dark" : scheme;' in app_redirect("/", "dark")
    assert 'var pick = scheme === null ? "" : scheme;' in app_redirect("/", "")
    assert 'var pick = scheme === null ? "" : scheme;' in app_redirect("/", "purple")
    assert "%SCHEME%" not in app_redirect("/", "light")


def test_the_connection_panels_are_two_across_and_one_on_a_narrow_window():
    css = APP_TEMPLATE
    assert ".panels { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));" in css
    assert "@media (max-width: 52em) { .panels { grid-template-columns: minmax(0, 1fr); } }" in css
    assert "main:has(.panels) { max-width: 70em; }" in css


def fake(path, method="GET", cookie="", connections=None, status_args=None):
    out = {}
    handler = SimpleNamespace(
        callback_page=False,
        request=SimpleNamespace(path=path, method=method),
        conf=SimpleNamespace(page_template=DEFAULT_TEMPLATE),
        settings={"connections": connections or {}},
        set_status=lambda s: None,
        set_header=lambda k, v: None,
        finish=lambda html: out.update(html=html),
    )
    handler.app_mode = path.startswith("/_assistant/app")
    handler.scheme = cookie
    return handler, out


def test_a_page_under_app_uses_the_app_template_with_its_links_and_scheme():
    handler, out = fake("/_assistant/app/server", cookie="dark", connections={"github": 1})
    Base.page(handler, "Server", '<a href="/">Back</a>')
    html = out["html"]
    assert '<html lang="en" data-scheme="dark">' in html and 'class="bar"' in html
    assert 'href="/_assistant/app/">Back' in html
    assert 'href="/_assistant/app/connections"' in html
    assert "display-mode" not in html


def test_an_error_page_under_app_keeps_the_user_in_the_app():
    handler, out = fake("/_assistant/app/server", "POST")
    Base.page(
        handler, "Server not changed", "<a class='button' href='/_assistant/server'>Back</a>", 502
    )
    assert "href='/_assistant/app/server'" in out["html"] and "boxed warn" in out["html"]


def test_a_normal_page_passes_the_saved_scheme_to_its_redirect():
    handler, out = fake("/_assistant/connections", cookie="dark")
    Base.page(handler, "Connections", "<p>x</p>")
    assert 'var pick = scheme === null ? "dark" : scheme;' in out["html"]


def test_a_normal_page_gets_the_app_window_redirect_only_for_a_get_that_worked():
    handler, out = fake("/_assistant/connections")
    Base.page(handler, "Connections", "<p>x</p>")
    assert 'location.replace("/_assistant/app/connections"' in out["html"]
    handler, out = fake("/_assistant/connections")
    Base.page(handler, "Connections", "<p>x</p>", 502)
    assert "location.replace" not in out["html"]
    handler, out = fake("/_assistant/server", "POST")
    Base.page(handler, "Server", "<p>x</p>")
    assert "location.replace" not in out["html"]
    handler, out = fake("/_assistant/open")
    Base.page(handler, "Open", "<p>x</p>")
    assert "location.replace" not in out["html"]


def scheme_handler(cookie_value=None, https=False):
    cookies, cleared = {}, []
    handler = SimpleNamespace(
        request=SimpleNamespace(protocol="https" if https else "http"),
        get_cookie=lambda name, default=None: cookies.get(name, default),
        set_cookie=lambda name, value, **kw: cookies.update({name: (value, kw)}),
        clear_cookie=lambda name, **kw: cleared.append(name),
    )
    handler._cookie = lambda name: Base._cookie(handler, name)
    if cookie_value:
        cookies[SCHEME_COOKIE] = cookie_value
    return handler, cookies, cleared


def test_the_scheme_is_kept_in_a_cookie_that_script_cannot_read():
    handler, cookies, _ = scheme_handler(https=True)
    Base.set_scheme(handler, "dark")
    value, kw = cookies["__Host-" + SCHEME_COOKIE]
    assert value == "dark" and kw["httponly"] and kw["secure"] and kw["path"] == "/"
    assert kw["samesite"] == "Lax" and kw["expires_days"] == 30
    assert handler._scheme == "dark"


@pytest.mark.parametrize("chosen", ["", "system", "DARK", "dark;x"])
def test_any_other_scheme_removes_the_cookie_and_follows_the_system(chosen):
    handler, cookies, cleared = scheme_handler(cookie_value="dark")
    Base.set_scheme(handler, chosen)
    assert cleared == [SCHEME_COOKIE] and handler._scheme == ""


def test_the_scheme_is_read_from_the_cookie_and_only_light_or_dark_count():
    for stored, expected in (("light", "light"), ("dark", "dark"), ("sepia", ""), (None, "")):
        handler, _, _ = scheme_handler(cookie_value=stored)
        assert Base.scheme.fget(handler) == expected


def test_the_app_template_draws_the_brand_icons_of_the_connection_panels():
    from n2snassistant.router.connection_handlers import ICONS

    for icon in ICONS.values():
        assert "." + icon.split()[-1] + " { --icon: url(" in APP_TEMPLATE
    assert (
        "mask: var(--icon)" in APP_TEMPLATE and "https://" not in APP_TEMPLATE.split("<style>")[1]
    )


@pytest.mark.parametrize("template", [APP_TEMPLATE, DEFAULT_TEMPLATE])
def test_the_status_table_and_the_profile_row_fit_a_phone(template):
    assert "@media (max-width: 36em)" in template and "table.status tr" in template
    assert "flex-wrap: wrap" in template and "max-width: 22em" in template


@pytest.mark.parametrize(
    ("path", "app"),
    [
        ("/_assistant/app", True),
        ("/_assistant/app/", True),
        ("/_assistant/app/server", True),
        ("/_assistant/apple", False),
        ("/_assistant/server", False),
        ("/", False),
    ],
)
def test_the_app_root_is_app_mode_with_or_without_the_trailing_slash(path, app):
    handler = SimpleNamespace(request=SimpleNamespace(path=path))
    assert Base.app_mode.fget(handler) is app
