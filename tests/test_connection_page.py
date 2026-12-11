"""What the connections page tells a user whose connect failed."""

import json

from n2snassistant.router.connection_handlers import HINTS, failure


def test_a_wrong_organization_says_what_to_choose_on_slacks_page():
    page = failure(
        json.dumps({"ok": False, "error": "wrong_organization", "detail": "workspace T1 <b>"})
    )
    assert "<code>wrong_organization</code>" in page
    assert HINTS["wrong_organization"] in page and "An organization" in page
    assert "workspace T1 &lt;b&gt;" in page  # escaped, never raw


def test_an_unknown_error_shows_its_code_without_a_hint():
    page = failure(json.dumps({"ok": False, "error": "ratelimited", "detail": ""}))
    assert "<code>ratelimited</code>" in page and page.count("<p>") == 1


def test_an_answer_that_is_not_json_is_shown_as_it_is():
    assert failure("502: bad gateway <x>") == "<p><code>502: bad gateway &lt;x&gt;</code></p>"


def test_a_token_for_another_account_says_what_to_do():
    page = failure(
        json.dumps({"ok": False, "error": "wrong_account", "detail": "signed in as 'x'"})
    )
    assert HINTS["wrong_account"] in page and "your own account" in page
