"""What the connections page tells a user whose connect failed."""

import json
import time
from types import SimpleNamespace

from n2snassistant.router.connection_handlers import (
    HINTS,
    ConnectionsPage,
    failure,
    start_failure,
)


def test_a_wrong_organization_says_what_to_choose_on_slacks_page():
    page = failure(
        json.dumps({"ok": False, "error": "wrong_organization", "detail": "workspace T1 <b>"})
    )
    assert "<code>wrong_organization</code>" in page
    assert HINTS["wrong_organization"] in page and "An organization" in page
    assert "workspace T1 &lt;b&gt;" in page  # escaped, never raw


def test_an_unknown_error_shows_its_code_without_a_hint():
    page = failure(json.dumps({"ok": False, "error": "ratelimited", "detail": ""}))
    assert "<code>ratelimited</code>" in page
    assert page.startswith("<p>The connection could not be completed.</p>")


def test_an_answer_that_is_not_json_is_shown_as_it_is():
    assert "<code>502: bad gateway &lt;x&gt;</code>" in failure("502: bad gateway <x>")


def test_the_sentence_comes_before_the_code():
    page = failure(json.dumps({"ok": False, "error": "wrong_account", "detail": ""}))
    assert page.index(HINTS["wrong_account"]) < page.index("<code>wrong_account</code>")


def test_an_unknown_provider_tells_the_user_to_restart_the_server():
    page = start_failure(json.dumps({"ok": False, "error": "unknown_provider"}))
    assert "Stop it and start it again on the Server page" in page
    assert "{" not in page and "unknown_provider" not in page


def test_another_start_error_is_a_sentence_and_the_code():
    page = start_failure(json.dumps({"ok": False, "error": "boom"}))
    assert page.startswith("<p>The connection could not be started.</p>")
    assert "<code>boom</code>" in page


def _valid_for(seconds):
    provider = SimpleNamespace(name="jira", title="Jira", description="", help="")
    state = {"connected": True, "login": "jdoe", "expires_at": time.time() + seconds}
    return ConnectionsPage.section(provider, state)


def test_a_token_with_under_an_hour_left_shows_no_hours():
    page = _valid_for(59 * 60 + 30)
    assert "about 59 min " in page and " h " not in page


def test_a_token_with_hours_left_shows_both():
    assert "about 7 h 3 min " in _valid_for(7 * 3600 + 3 * 60 + 30)


def test_a_token_for_another_account_says_what_to_do():
    page = failure(
        json.dumps({"ok": False, "error": "wrong_account", "detail": "signed in as 'x'"})
    )
    assert HINTS["wrong_account"] in page and "your own account" in page
