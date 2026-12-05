import json
import os

import pytest

from n2snassistant.server import settings
from n2snassistant.server.settings import (
    read_choices,
    remember,
    remembered,
    shown,
    start_dir,
    usable,
)

SITE = "/site/default"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    for name in ("Projects", "assistant", ".ssh", ".config"):
        (tmp_path / name).mkdir()
    return tmp_path


def write(home, content):
    f = home / ".config" / "n2snassistant.json"
    f.write_text(content if isinstance(content, str) else json.dumps(content))


def test_no_file_means_the_site_default_and_no_choices(home):
    assert read_choices() == ([], "")
    assert start_dir(SITE) == (SITE, "")


def test_dirs_lists_the_choices_and_the_first_usable_one_starts(home):
    write(home, {"dirs": ["~/Projects", str(home / "assistant")]})
    choices, note = read_choices()
    assert note == "" and [c.path for c in choices] == [
        str(home / "Projects"),
        str(home / "assistant"),
    ]
    assert start_dir(SITE) == (str(home / "Projects"), "")


def test_cwd_is_a_one_entry_list(home):
    write(home, {"cwd": "~/Projects"})
    assert [c.path for c in read_choices()[0]] == [str(home / "Projects")]


def test_unknown_keys_and_a_missing_dirs_are_ignored(home):
    write(home, {"model": "x"})
    assert start_dir(SITE) == (SITE, "")


@pytest.mark.parametrize(
    ("wanted", "reason"),
    [
        (5, "not a path"),
        ("", "not a path"),
        ("Projects", "not an absolute path"),
        ("~/missing", "not an existing directory"),
        ("~", "not a directory inside your home"),
        ("/tmp", "not a directory inside your home"),
        ("~/.ssh", "inside a dot-directory"),
        ("~/.config", "inside a dot-directory"),
    ],
)
def test_a_bad_entry_is_listed_with_its_reason_and_the_others_still_work(home, wanted, reason):
    write(home, {"dirs": [wanted, "~/assistant"]})
    choices, _ = read_choices()
    assert choices[0].refused == reason and choices[0].path == ""
    assert [c.path for c in usable(choices)] == [str(home / "assistant")]
    assert start_dir(SITE) == (str(home / "assistant"), "")


def test_no_usable_entry_keeps_the_site_default_and_says_why(home):
    write(home, {"dirs": ["~/.ssh"]})
    cwd, note = start_dir(SITE)
    assert cwd == SITE and "no usable entry" in note and "inside a dot-directory" in note


@pytest.mark.parametrize(
    ("content", "note"),
    [
        ("{not json", "cannot be read as JSON"),
        ("[1]", "not a JSON object"),
        ({"dirs": "~/Projects"}, "dirs is not a list"),
    ],
)
def test_a_broken_file_keeps_the_site_default_and_says_why(home, content, note):
    write(home, content)
    cwd, got = start_dir(SITE)
    assert cwd == SITE and note in got


def test_a_symlink_into_a_dot_directory_or_out_of_home_is_refused(home, tmp_path_factory):
    os.symlink(home / ".ssh", home / "innocent")
    os.symlink(tmp_path_factory.mktemp("outside"), home / "elsewhere")
    write(home, {"dirs": ["~/innocent", "~/elsewhere"]})
    reasons = [c.refused for c in read_choices()[0]]
    assert reasons == ["inside a dot-directory", "not a directory inside your home"]


def test_shown_abbreviates_the_home(home):
    assert shown(str(home / "Projects")) == "~/Projects"
    assert shown("/nsls2/data") == "/nsls2/data"


def test_the_last_choice_is_remembered_and_starts_the_next_server(home):
    write(home, {"dirs": ["~/Projects", "~/assistant"]})
    remember(str(home / "assistant"))
    assert remembered() == str(home / "assistant")
    assert (home / ".local" / "state" / "n2snassistant.json").is_file()
    assert start_dir(SITE) == (str(home / "assistant"), "")


def test_a_remembered_directory_that_is_no_longer_listed_is_ignored(home):
    write(home, {"dirs": ["~/Projects"]})
    remember(str(home / "assistant"))
    assert start_dir(SITE) == (str(home / "Projects"), "")


def test_xdg_state_home_is_honoured_and_a_broken_state_file_is_ignored(home, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "st"))
    remember(str(home / "Projects"))
    assert (home / "st" / "n2snassistant.json").is_file()
    (home / "st" / "n2snassistant.json").write_text("{not json")
    assert remembered() == ""
    assert settings.state_file() == home / "st" / "n2snassistant.json"
