import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from tornado import web
from tornado.httputil import HTTPHeaders

from n2snassistant.router.handlers import Base, Logout, ServerPage
from n2snassistant.router.hub import HubClient, HubError
from n2snassistant.router.pages import USAGE_NOTE, landing_user, server_page, when

NOW = datetime(2026, 12, 9, 15, 30, tzinfo=UTC)
SERVER = {"started": "2026-12-09T15:00:00.000000Z", "last_activity": "2026-12-09T15:28:00Z"}


def actions(html):
    return [a for a in ("start", "stop", "delete") if f'name="action" value="{a}"' in html]


def test_a_running_server_offers_stop_and_delete_with_a_confirmation():
    html = server_page("running", SERVER, NOW)
    assert actions(html) == ["stop", "delete"] and "Running" in html
    assert 'onsubmit="return confirm(' in html
    assert "30 min ago (2026-12-09 10:00 EST)" in html and "2 min ago" in html


def test_a_starting_server_can_be_cancelled_and_shows_the_waiting_steps():
    html = server_page("pending:spawn", SERVER, NOW)
    assert actions(html) == ["stop"] and "Starting" in html and 'class="steps"' in html


def test_stop_and_delete_forms_wait_for_the_hub_like_start_does():
    html = server_page("running", SERVER, NOW)
    assert html.count('<form class="stops"') == 2
    assert 'class="starts"' not in html
    for value in ("stop", "delete"):
        assert f'name="action" value="{value}"' in html


def test_a_stopping_server_offers_nothing():
    assert actions(server_page("pending:stop", SERVER, NOW)) == []


def test_a_stopped_server_can_be_started_or_deleted_and_no_server_only_started():
    assert actions(server_page("stopped", SERVER, NOW)) == ["start", "delete"]
    html = server_page("stopped", {}, NOW)
    assert actions(html) == ["start"] and "No server" in html and "Last activity" not in html
    assert html.count('<form class="starts"') == 1 and 'value="start"' in html


def test_times_are_eastern_with_the_zone_and_summer_time():
    assert when("2026-07-01T14:00:00Z", datetime(2026, 7, 4, 14, tzinfo=UTC)) == (
        "3 days ago (2026-07-01 10:00 EDT)"
    )
    assert when(None, NOW) == "—"


def test_the_landing_page_has_server_and_jupyterhub_buttons_before_sign_out():
    html = landing_user("j", "running", {}, {})
    assert '<a class="button " href="/_assistant/server">Server</a>' in html
    hub = '<a class="button " href="/_assistant/hub">JupyterHub</a>'
    assert hub in html and "<small><a" not in html
    assert html.index(hub) < html.index('href="/_assistant/logout"')


class FakeHTTP:
    def __init__(self, error=None):
        self.requests, self.error = [], error

    async def fetch(self, req):
        self.requests.append(req)
        if self.error:
            raise self.error
        return SimpleNamespace(body=b"")


def hub(error=None):
    client = HubClient("http://hub/hub/api", "http://hub", "oc")
    client.http = FakeHTTP(error)
    return client


async def test_stop_and_delete_call_the_hub_with_the_right_url_and_body():
    client = hub()
    await client.stop_server("j doe", "t")
    await client.stop_server("j doe", "t", remove=True)
    stop, delete = client.http.requests
    assert stop.method == delete.method == "DELETE"
    assert stop.url == "http://hub/hub/api/users/j%20doe/servers/oc" and stop.body is None
    assert json.loads(delete.body) == {"remove": True}


async def test_a_server_the_hub_does_not_know_counts_as_stopped():
    from tornado.httpclient import HTTPClientError

    await hub(HTTPClientError(404)).stop_server("j", "t", remove=True)
    with pytest.raises(HubError):
        await hub(HTTPClientError(403)).stop_server("j", "t", remove=True)


class FakeHub:
    server_name = "oc"

    def __init__(self, error=None):
        self.calls, self.error = [], error

    async def start_server(self, name, token, options):
        self.calls.append(("start", name, options))

    async def stop_server(self, name, token, remove=False):
        if self.error:
            raise self.error
        self.calls.append(("delete" if remove else "stop", name))


def post(what, error=None):
    shown = {}
    handler = SimpleNamespace(
        current_user={"name": "jdoe"},
        user_name="jdoe",
        user_token="t",
        hub=FakeHub(error),
        conf=SimpleNamespace(spawn_options={"profile": "p"}, hub_url="https://hub.example.org/"),
        settings={"signin_cache": {("jdoe", "a"): 1, ("other", "a"): 1}},
        get_body_argument=lambda name, default="": what,
        redirect=lambda url: shown.update(redirect=url),
        page=lambda title, body, code=200: shown.update(title=title, body=body, code=code),
    )
    return handler, shown


async def test_each_action_reaches_the_hub_for_the_signed_in_user_only():
    for what, call in (("start", ("start", "jdoe", {"profile": "p"})), ("stop", ("stop", "jdoe"))):
        handler, shown = post(what)
        await ServerPage.post(handler)
        assert handler.hub.calls == [call] and shown == {"redirect": "/_assistant/server"}
    handler, _ = post("delete")
    await ServerPage.post(handler)
    assert handler.hub.calls == [("delete", "jdoe")]
    assert list(handler.settings["signin_cache"]) == [("other", "a")]


async def test_an_unknown_action_is_refused():
    handler, _ = post("reboot")
    with pytest.raises(web.HTTPError) as e:
        await ServerPage.post(handler)
    assert e.value.status_code == 400 and handler.hub.calls == []


async def test_a_delete_without_the_scope_says_to_sign_in_again():
    handler, shown = post("delete", HubError(403, "Action is not authorized"))
    await ServerPage.post(handler)
    assert shown["code"] == 403 and "sign out of JupyterHub" in shown["body"]
    assert "href='https://hub.example.org/hub/logout'" in shown["body"]


def test_a_cross_site_post_is_refused():
    def check(headers):
        request = SimpleNamespace(
            headers=HTTPHeaders(headers), method="POST", host="a.example", protocol="https"
        )
        Base.check_xsrf_cookie(SimpleNamespace(request=request))

    check({"Sec-Fetch-Site": "same-origin"})
    for headers in ({"Sec-Fetch-Site": "cross-site"}, {"Origin": "https://evil.example"}, {}):
        with pytest.raises(web.HTTPError) as e:
            check(headers)
        assert e.value.status_code == 403


def logout_handler(signin, connections):
    shown, calls = {}, []

    class Hub:
        async def server_api(self, name, token, path, method="GET", timeout=30, limited=True):
            calls.append((name, path, method))

    handler = SimpleNamespace(
        current_user={"name": "jdoe"},
        user_name="jdoe",
        user_token="t",
        hub=Hub(),
        conf=SimpleNamespace(signin=signin, hub_url="https://hub.example"),
        settings={
            "signin_cache": {("jdoe", "a"): 1},
            "connections": connections,
            "signed_out": {},
            "open_requests": {},
        },
        hub_auth=SimpleNamespace(clear_cookie=lambda h: None),
        pop_state_cookie=lambda name: None,
        _cookie=lambda name: (name, False),
        end_open_requests=lambda: None,
        set_secure_cookie=lambda *a, **k: None,
        page=lambda title, body, code=200: shown.update(title=title, body=body),
    )
    return handler, calls, shown


@pytest.mark.parametrize(
    ("signin", "connections"),
    [(True, {}), (False, {"github": object()}), (False, {})],
)
async def test_logout_always_reaches_the_server_which_stops_opencode(signin, connections):
    handler, calls, shown = logout_handler(signin, connections)
    await Logout.post(handler)
    assert calls == [("jdoe", "/assistant/auth/logout", "POST")]
    assert shown["title"] == "Signed out" and handler.settings["signin_cache"] == {}
    # The web UI's session on its own host name ends too.
    assert "jdoe" in handler.settings["signed_out"]


async def test_logout_does_not_claim_opencode_stopped_when_the_server_call_failed():
    handler, calls, shown = logout_handler(True, {})

    async def unreachable(*a, **k):
        raise HubError(503, "server not running")

    handler.hub.server_api = unreachable
    await Logout.post(handler)
    assert "OpenCode stopped" not in shown["body"]
    assert "OpenCode, its tokens" in shown["body"]


def versions_page(status, usage=None, state="running"):
    """The Server page of a server whose /assistant/status answers `status`
    and /assistant/usage `usage`, or fails (a HubError)."""
    shown = {}

    class Hub:
        def __init__(self):
            self.calls = []

        async def user_model(self, name, token, include_stopped=False):
            return {}

        def server_state(self, model):
            return state

        def server_model(self, model):
            return SERVER

        async def server_api(self, name, token, path, **kwargs):
            # A hung server must not hold up the page's Stop and Delete.
            assert (
                kwargs.get("timeout", 30) <= {"/assistant/status": 5, "/assistant/usage": 8}[path]
            )
            self.calls.append(path)
            answer = status if path == "/assistant/status" else usage
            if isinstance(answer, Exception):
                raise answer
            return answer

    handler = SimpleNamespace(
        user_name="jdoe",
        user_token="t",
        hub=Hub(),
        settings={
            "assistant": SimpleNamespace(ui_url="https://ui.example.org"),
            "cookie_secret": b"fake-cookie-secret",
        },
        page=lambda title, body, code=200, refresh=False: shown.update(body=body),
    )
    return handler, shown


async def test_the_server_page_shows_the_versions_of_the_assistant_the_server_and_opencode():
    from n2snassistant import __version__

    handler, shown = versions_page({"version": "0.9.9", "opencode": {"version": "2.5.1"}})
    await ServerPage.get.__wrapped__(handler)
    assert f"<th>Assistant</th><td>{__version__}</td>" in shown["body"]
    assert "<th>OpenCode server</th><td>0.9.9</td>" in shown["body"]
    assert "<th>OpenCode</th><td>2.5.1</td>" in shown["body"]


@pytest.mark.parametrize(
    "status",
    [
        {},
        {"opencode": {"version": None}},
        HubError(502, "down"),
        None,
        [],
        {"opencode": "x"},
        {"version": 1, "opencode": {"version": ["2.5.1"]}},
    ],
)
async def test_a_version_that_is_not_known_is_shown_as_unknown(status):
    handler, shown = versions_page(status)
    await ServerPage.get.__wrapped__(handler)
    assert "<th>OpenCode server</th><td>unknown</td>" in shown["body"]
    assert "<th>OpenCode</th><td>unknown</td>" in shown["body"]


def test_a_version_from_the_server_is_escaped():
    html = server_page("running", SERVER, NOW, versions=[("OpenCode", "<b>2</b>")])
    assert "&lt;b&gt;2&lt;/b&gt;" in html and "<b>2</b>" not in html


async def test_the_server_page_links_to_the_touch_bar_choice_on_the_users_own_web_ui():
    from n2snassistant.router.handlers import ui_label

    handler, shown = versions_page({})
    await ServerPage.get.__wrapped__(handler)
    ui = f"https://{ui_label(b'fake-cookie-secret', 'jdoe')}.ui.example.org"
    for value in ("hide", "show", "auto"):
        assert f'href="{ui}/?assistant-touch-bar={value}"' in shown["body"]


def choice_row(html):
    start = html.index("<th>OpenCode choice</th><td>") + len("<th>OpenCode choice</th><td>")
    return html[start : html.index("</td>", start)]


@pytest.mark.parametrize(
    ("opencode", "row"),
    [
        ({"choice": "", "next_choice": "", "next_note": ""}, "site default"),
        ({"choice": "2.6.0", "next_choice": "2.6.0", "next_note": ""}, "2.6.0"),
        ({"choice": None, "next_choice": "2.6.0", "next_note": ""}, "2.6.0"),
        (
            {"choice": "2.6.0", "next_choice": "", "next_note": ""},
            "2.6.0<br><small>From the next start: site default</small>",
        ),
        (
            {"choice": "", "next_choice": "", "next_note": "OpenCode 9 is not offered"},
            "site default<br><small>OpenCode 9 is not offered</small>",
        ),
        (
            {"choice": None, "next_choice": "<b>", "next_note": "<i>"},
            "&lt;b&gt;<br><small>&lt;i&gt;</small>",
        ),
    ],
)
def test_the_server_page_shows_the_opencode_choice_and_why_it_was_refused(opencode, row):
    html = server_page("running", SERVER, NOW, opencode=opencode)
    assert choice_row(html) == row
    assert "~/.config/n2snassistant.json" in html


@pytest.mark.parametrize("opencode", [None, {"version": "2.5.1"}])
def test_a_server_that_reports_no_choice_shows_no_row_and_no_help(opencode):
    html = server_page("running", SERVER, NOW, opencode=opencode)
    assert "OpenCode choice" not in html


async def test_the_server_page_passes_the_servers_opencode_choice_on():
    handler, shown = versions_page(
        {"opencode": {"version": "2.6.0", "choice": "2.6.0", "next_choice": "2.6.0"}}
    )
    await ServerPage.get.__wrapped__(handler)
    assert choice_row(shown["body"]) == "2.6.0"


USAGE = {
    "tier": "standard",
    "day": {"limit": 5_000_000, "used": 1_250_000, "resets": "2026-12-28T05:00:00Z"},
    "month": {"limit": 100_000_000, "used": 12_000_000, "resets": "2027-01-01T05:00:00Z"},
    "note": "Example note",
    "as_of": "2026-12-27T15:00:00Z",
}


def usage_part(html):
    return html[html.index("<h2>AI gateway</h2>") :] if "<h2>AI gateway</h2>" in html else ""


def test_the_server_page_shows_the_ai_gateway_usage():
    html = usage_part(server_page("running", SERVER, NOW, usage={"ok": True, "usage": USAGE}))
    assert "<th>Tier</th><td>standard</td>" in html
    assert "<th>Today</th><td>1.2M of 5M tokens (25%)" in html
    assert "Starts again 2026-12-28 00:00 EST" in html
    assert "<th>This month</th><td>12M of 100M tokens (12%)" in html
    assert f"<th>Note</th><td>{USAGE_NOTE}</td>" in html
    assert "<th>As of</th><td>2026-12-27 10:00 EST</td>" in html


def test_the_usage_figure_is_quota_used_and_a_far_larger_used_is_named():
    usage = {**USAGE, "day": {"limit": 100, "used": 10_000, "quota_used": 3, "resets": None}}
    html = usage_part(server_page("running", SERVER, NOW, usage={"ok": True, "usage": usage}))
    assert (
        "<th>Today</th><td>3 of 100 tokens (3%)<br><small>10k processed, cache included</small>"
        in html
    )


def test_the_usage_figure_is_used_when_there_is_no_quota_used_and_none_when_it_is_null():
    day = {"limit": 100, "used": 10_000, "resets": None}
    html = usage_part(
        server_page("running", SERVER, NOW, usage={"ok": True, "usage": {**USAGE, "day": day}})
    )
    assert "<th>Today</th><td>10k of 100 tokens (10000%)</td>" in html
    day["quota_used"] = None
    html = usage_part(
        server_page("running", SERVER, NOW, usage={"ok": True, "usage": {**USAGE, "day": day}})
    )
    assert "<th>Today</th><td>Not counted yet, of 100 tokens</td>" in html


def test_a_used_up_to_twice_quota_used_names_no_processed_figure():
    usage = {**USAGE, "day": {"limit": 100, "used": 20, "quota_used": 10, "resets": None}}
    html = usage_part(server_page("running", SERVER, NOW, usage={"ok": True, "usage": usage}))
    assert "processed" not in html


COST = {"currency": "USD", "day": 64.234, "month": 3459.55}


def test_the_server_page_shows_the_cost_and_says_it_is_approximate():
    usage = {"ok": True, "usage": {**USAGE, "cost": COST}}
    html = usage_part(server_page("running", SERVER, NOW, usage=usage))
    assert "<th>Cost</th><td>$64.23 today, $3,459.55 this month</td>" in html
    assert f"<th>Note</th><td>{USAGE_NOTE}</td>" in html


@pytest.mark.parametrize(
    "cost",
    [
        None,
        "x",
        {"currency": "EUR", "day": 1, "month": 1},
        {"currency": "USD", "day": None, "month": None},
        {"currency": "USD", "day": None, "month": -0.5},
        {"currency": "USD", "day": True, "month": "5"},
    ],
)
def test_the_server_page_shows_no_cost_row_without_usable_usd_figures(cost):
    usage = {"ok": True, "usage": {**USAGE, "cost": cost}}
    html = usage_part(server_page("running", SERVER, NOW, usage=usage))
    assert "<th>Cost</th>" not in html


def test_the_cost_row_says_not_known_for_a_missing_period():
    cost = {"currency": "USD", "day": None, "month": 5}
    usage = {"ok": True, "usage": {**USAGE, "cost": cost}}
    html = usage_part(server_page("running", SERVER, NOW, usage=usage))
    assert "<th>Cost</th><td>not known today, $5.00 this month</td>" in html


def test_the_note_is_the_pages_own_whatever_the_gateway_sends():
    usage = {
        "ok": True,
        "usage": {**USAGE, "note": "<script>Used counts every token", "cost": None},
    }
    html = usage_part(server_page("running", SERVER, NOW, usage=usage))
    assert "<script>" not in html and "Used counts" not in html
    assert f"<th>Note</th><td>{USAGE_NOTE}</td>" in html


def test_usage_not_counted_yet_and_text_from_the_gateway_is_escaped():
    usage = {
        **USAGE,
        "tier": "<b>",
        "note": "<script>",
        "day": {"limit": 5_000_000, "used": None, "resets": "not a time"},
        "month": {"limit": None, "used": 950, "resets": "9999-12-31T23:59:59-05:00"},
        "as_of": "0001-01-01T00:00:00Z",
    }
    html = usage_part(server_page("running", SERVER, NOW, usage={"ok": True, "usage": usage}))
    assert "<th>Tier</th><td>&lt;b&gt;</td>" in html
    assert "<th>Today</th><td>Not counted yet, of 5M tokens</td>" in html
    assert "<th>This month</th><td>950 tokens</td>" in html
    assert "<script>" not in html and "As of" not in html and "Starts again" not in html


@pytest.mark.parametrize(
    ("usage", "text"),
    [
        (None, None),
        ({"ok": False, "error": "not_configured"}, None),
        ({"ok": False, "error": "not_signed_in"}, "Sign in to see your usage."),
        ({"ok": False, "error": "blocked"}, "Your AI gateway access is blocked."),
        ({"ok": False, "error": "unavailable", "status": 403}, "Usage not available right now."),
        ({"ok": False, "error": "rate_limited"}, "Usage not available right now."),
        ({"ok": True, "usage": "odd"}, "Usage not available right now."),
    ],
)
def test_the_usage_section_when_there_are_no_figures(usage, text):
    html = usage_part(server_page("running", SERVER, NOW, usage=usage))
    assert html == ("" if text is None else f"<h2>AI gateway</h2><p>{text}</p>")


async def test_the_server_page_asks_the_server_for_its_usage():
    handler, shown = versions_page({}, {"ok": True, "usage": USAGE})
    await ServerPage.get.__wrapped__(handler)
    # The status first: a slow usage call must not hold it up in the token holder.
    assert handler.hub.calls == ["/assistant/status", "/assistant/usage"]
    assert "<th>Tier</th><td>standard</td>" in shown["body"]


@pytest.mark.parametrize("usage", [HubError(404, "not found"), None, [], "x"])
async def test_an_older_or_failing_server_shows_no_usage(usage):
    handler, shown = versions_page({"version": "0.9.9"}, usage)
    await ServerPage.get.__wrapped__(handler)
    assert "AI gateway" not in shown["body"]
    assert "<th>OpenCode server</th><td>0.9.9</td>" in shown["body"]


@pytest.mark.parametrize("state", ["stopped", "pending:spawn"])
async def test_a_server_that_is_not_running_is_not_asked(state):
    handler, shown = versions_page({}, {"ok": True, "usage": USAGE}, state=state)
    await ServerPage.get.__wrapped__(handler)
    assert handler.hub.calls == [] and "AI gateway" not in shown["body"]
