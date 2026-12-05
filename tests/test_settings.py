import json
import os

import pytest

from n2snassistant.server.settings import choose_cwd

SITE = "/site/default"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "Projects").mkdir()
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".config").mkdir()
    return tmp_path


def write(home, content):
    f = home / ".config" / "n2snassistant.json"
    f.write_text(content if isinstance(content, str) else json.dumps(content))


def test_no_file_uses_the_site_default(home):
    assert choose_cwd(SITE) == (SITE, "")


def test_a_directory_in_home_is_used_with_or_without_the_tilde(home):
    write(home, {"cwd": "~/Projects"})
    assert choose_cwd(SITE) == (str(home / "Projects"), "")
    write(home, {"cwd": str(home / "Projects")})
    assert choose_cwd(SITE) == (str(home / "Projects"), "")


def test_unknown_keys_and_a_missing_cwd_are_ignored(home):
    write(home, {"model": "x"})
    assert choose_cwd(SITE) == (SITE, "")


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("{not json", "cannot be read as JSON"),
        ("[1]", "not a JSON object"),
        ({"cwd": 5}, "not a path"),
        ({"cwd": ""}, "not a path"),
        ({"cwd": "Projects"}, "not an absolute path"),
        ({"cwd": "~/missing"}, "not an existing directory"),
        ({"cwd": "~"}, "not a directory inside your home"),
        ({"cwd": "/tmp"}, "not a directory inside your home"),
        ({"cwd": "~/.ssh"}, "inside a dot-directory"),
        ({"cwd": "~/.config"}, "inside a dot-directory"),
    ],
)
def test_a_bad_setting_keeps_the_site_default_and_says_why(home, content, reason):
    write(home, content)
    cwd, note = choose_cwd(SITE)
    assert cwd == SITE and reason in note


def test_a_symlink_into_a_dot_directory_is_refused(home):
    os.symlink(home / ".ssh", home / "innocent")
    write(home, {"cwd": "~/innocent"})
    cwd, note = choose_cwd(SITE)
    assert cwd == SITE and "dot-directory" in note


def test_a_symlink_out_of_home_is_refused(home, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    os.symlink(outside, home / "elsewhere")
    write(home, {"cwd": "~/elsewhere"})
    cwd, note = choose_cwd(SITE)
    assert cwd == SITE and "inside your home" in note
