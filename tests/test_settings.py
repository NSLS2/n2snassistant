import json
import os

import pytest

from n2snassistant.server import settings
from n2snassistant.server.settings import (
    read_profiles,
    remember,
    remembered,
    shown,
    start_profile,
    usable,
)

SITE = "/site/default"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    for name in ("Projects", "assistant", ".ssh", ".config", "data", "scratch"):
        (tmp_path / name).mkdir()
    return tmp_path


def write(home, content):
    f = home / ".config" / "n2snassistant.json"
    f.write_text(content if isinstance(content, str) else json.dumps(content))


def started(home):
    profile, note = start_profile(SITE)
    return (profile.name if profile else None), note


def test_no_file_means_the_site_default_and_no_profiles(home):
    assert read_profiles(SITE) == ([], "")
    assert start_profile(SITE) == (None, "")


def test_profiles_with_their_paths_and_the_first_usable_one_starts(home):
    write(
        home,
        {
            "profiles": {
                "xpd": {"dir": "~/Projects", "ro": ["~/data", "/usr"], "rw": ["~/scratch"]},
                "plain": {"dir": str(home / "assistant")},
            }
        },
    )
    profiles, note = read_profiles(SITE)
    assert note == ""
    assert [(p.name, p.path, p.ro, p.rw) for p in profiles] == [
        ("xpd", str(home / "Projects"), ["~/data", "/usr"], ["~/scratch"]),
        ("plain", str(home / "assistant"), [], []),
    ]
    assert started(home) == ("xpd", "")


def test_ports_are_read_as_strings(home):
    write(home, {"profiles": {"p": {"publish": [8888, "9000:8000"], "host_port": ["5432"]}}})
    profile = read_profiles(SITE)[0][0]
    assert profile.publish == ["8888", "9000:8000"] and profile.host_port == ["5432"]
    assert profile.refused == ""


def test_default_is_listed_first_and_starts(home):
    write(
        home,
        {"default": "b", "profiles": {"a": {"dir": "~/Projects"}, "b": {"dir": "~/assistant"}}},
    )
    assert [p.name for p in read_profiles(SITE)[0]] == ["b", "a"]
    assert started(home) == ("b", "")


def test_a_profile_without_dir_starts_in_the_site_default(home):
    write(home, {"profiles": {"mounts": {"ro": ["~/data"]}}})
    profile, _ = start_profile(SITE)
    assert profile.path == SITE and profile.ro == ["~/data"]


def test_the_older_dirs_and_cwd_forms_give_one_profile_per_directory(home):
    write(home, {"dirs": ["~/Projects", str(home / "assistant") + "/"]})
    profiles, _ = read_profiles(SITE)
    assert [(p.name, p.path) for p in profiles] == [
        ("Projects", str(home / "Projects")),
        ("assistant", str(home / "assistant")),
    ]
    write(home, {"cwd": "~/Projects"})
    assert [p.name for p in read_profiles(SITE)[0]] == ["Projects"]


def test_unknown_keys_and_no_profiles_are_ignored(home):
    write(home, {"model": "x"})
    assert start_profile(SITE) == (None, "")


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        ("~/Projects", "not an object"),
        ({"dir": 5}, "dir is not a path"),
        ({"dir": ""}, "dir is not a path"),
        ({"dir": "Projects"}, "dir is not an absolute path"),
        ({"dir": "~/missing"}, "~/missing is not an existing directory"),
        ({"dir": "~"}, "~ is not a directory inside your home"),
        ({"dir": "/tmp"}, "/tmp is not a directory inside your home"),
        ({"dir": "~/.ssh"}, "~/.ssh is inside a dot-directory"),
        ({"dir": "~/.config"}, "~/.config is inside a dot-directory"),
        ({"dir": "~/Projects", "ro": "~/data"}, "ro is not a list of paths"),
        ({"dir": "~/Projects", "rw": [5]}, "rw is not a list of paths"),
        ({"dir": "~/Projects", "ro": ["~/nowhere"]}, "~/nowhere does not exist"),
        ({"publish": "8888"}, "publish is not a list of ports"),
        ({"host_port": [True]}, "host_port is not a list of ports"),
    ],
)
def test_a_bad_profile_is_listed_with_its_reason_and_the_others_still_work(home, entry, reason):
    write(home, {"profiles": {"bad": entry, "good": {"dir": "~/assistant"}}})
    profiles, _ = read_profiles(SITE)
    assert profiles[0].refused == reason
    assert [p.name for p in usable(profiles)] == ["good"]
    assert started(home) == ("good", "")


def test_no_usable_profile_keeps_the_site_default_and_says_why(home):
    write(home, {"profiles": {"keys": {"dir": "~/.ssh"}}})
    profile, note = start_profile(SITE)
    assert profile is None and "no usable profile" in note and "inside a dot-directory" in note


@pytest.mark.parametrize(
    ("content", "note"),
    [
        ("{not json", "cannot be read as JSON"),
        ("[1]", "not a JSON object"),
        ({"dirs": "~/Projects"}, "dirs is not a list"),
        ({"profiles": ["~/Projects"]}, "profiles is not an object"),
    ],
)
def test_a_broken_file_keeps_the_site_default_and_says_why(home, content, note):
    write(home, content)
    profile, got = start_profile(SITE)
    assert profile is None and note in got


def test_a_symlink_into_a_dot_directory_or_out_of_home_is_refused(home, tmp_path_factory):
    os.symlink(home / ".ssh", home / "innocent")
    os.symlink(tmp_path_factory.mktemp("outside"), home / "elsewhere")
    write(home, {"dirs": ["~/innocent", "~/elsewhere"]})
    reasons = [p.refused for p in read_profiles(SITE)[0]]
    assert reasons == [
        "~/innocent is inside a dot-directory",
        "~/elsewhere is not a directory inside your home",
    ]


def test_a_dir_reached_through_a_symlink_is_refused(home):
    (home / "Projects" / "real").mkdir(parents=True)
    os.symlink(home / "Projects" / "real", home / "alias")
    write(home, {"dirs": ["~/alias", "~/Projects/real"]})
    profiles = read_profiles(SITE)[0]
    assert profiles[0].refused == "~/alias is reached through a symlink; give its real path"
    assert profiles[1].refused == ""


def test_shown_abbreviates_the_home(home):
    assert shown(str(home / "Projects")) == "~/Projects"
    assert shown("/opt/tools") == "/opt/tools"


def test_the_last_profile_is_remembered_and_starts_the_next_server(home):
    write(home, {"default": "a", "profiles": {"a": {"dir": "~/Projects"}, "b": {}}})
    remember("b")
    assert remembered() == "b"
    assert (home / ".local" / "state" / "n2snassistant.json").is_file()
    assert started(home) == ("b", "")


def test_a_remembered_profile_that_is_no_longer_usable_is_ignored(home):
    write(home, {"profiles": {"a": {"dir": "~/Projects"}, "b": {"dir": "~/gone"}}})
    remember("b")
    assert started(home) == ("a", "")


def test_a_profile_cannot_be_called_default(home):
    write(home, {"profiles": {"default": {"dir": "~/Projects"}, "a": {"dir": "~/assistant"}}})
    profiles = read_profiles(SITE)[0]
    assert "kept for the site's default directory" in profiles[0].refused
    assert started(home) == ("a", "")


def test_choosing_default_is_remembered_and_starts_with_no_profile(home):
    write(home, {"profiles": {"a": {"dir": "~/Projects"}}})
    remember("default")
    assert start_profile(SITE) == (None, "")


def test_xdg_state_home_is_honoured_and_a_broken_state_file_is_ignored(home, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "st"))
    remember("a")
    assert (home / "st" / "n2snassistant.json").is_file()
    (home / "st" / "n2snassistant.json").write_text("{not json")
    assert remembered() == ""
    assert settings.state_file() == home / "st" / "n2snassistant.json"


def test_only_the_home_itself_is_resolved(home, tmp_path_factory, monkeypatch):
    from n2snassistant.server.settings import real_home_path

    (home / "real").mkdir()
    os.symlink(home / "real", home / "alias")
    assert real_home_path("~/alias") == home.resolve() / "alias"
    assert real_home_path("~/real/../alias") == home.resolve() / "alias"
    linked = tmp_path_factory.mktemp("links") / "home"
    os.symlink(home, linked)
    monkeypatch.setenv("HOME", str(linked) + "/")
    assert real_home_path("~/real") == home.resolve() / "real"


def test_a_dir_with_dot_dot_is_refused(home):
    (home / "Projects" / "real").mkdir(parents=True)
    write(home, {"dirs": ["~/Projects/real/../real"]})
    assert read_profiles(SITE)[0][0].refused == (
        "~/Projects/real/../real has a .. in it; give the directory's real path"
    )
