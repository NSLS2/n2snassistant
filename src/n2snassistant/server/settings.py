"""The user's own settings file, `~/.config/n2snassistant.json`, read when the
server starts and again whenever the landing page asks for the choices (by the
extension, outside the sandbox). Unknown keys are ignored, so a later version
can add settings.

    {"default": "myprofile1",
     "opencode": "2.6.0",
     "profiles": {"myprofile1": {"dir": "~/myproject1"},
                  "myprofile2": {"dir": "~/myproject2",
                                 "ro": ["~/myreadonlydir"],
                                 "rw": ["~/mywritabledir"],
                                 "publish": ["8888"],
                                 "host_port": ["5432:15432"]}}}

A profile is a directory the sandbox starts in (and mounts read-write), extra
paths it mounts read-only (`ro`) and read-write (`rw`), and ports it opens
(`publish`: from the sandbox to the node; `host_port`: from the node's
loopback into the sandbox). The launcher
reads the same file (`bwopencode2 --bwprofile NAME`, n2snscripts) and mounts the
paths with its own checks; here `dir` must be an existing directory under the
user's home, not the home itself and not inside a dot-directory (`~/.ssh`,
`~/.config`, ...), and every `ro` and `rw` path must exist. The ports are only
shown here; the launcher checks them. A profile without
`dir` starts in the site's default directory. A refused profile is listed with
the reason. The older form, `{"dirs": [...]}` (or `{"cwd": "..."}`), gives one
profile per directory, named after its last part, as the launcher does.

A new server starts in the profile chosen last on the landing page (remembered
in `$XDG_STATE_HOME/n2snassistant.json`, default `~/.local/state`) while it is
still usable, else in the first usable one. `default` names the profile
listed first; the others keep the file's order. Without a usable profile the
site's default directory is used, with no profile. The landing page always
offers that as the choice `default` (so no profile may be called `default`),
and choosing it is remembered too.

`opencode` names one of the OpenCode builds the site offers (a directory of
the extension's `opencode_versions_dir`); it is read each time the sandbox
starts. `latest` is the newest build the site offers and `default` (also what
no `opencode` key means) is the pinned build the launcher installs. When the
choice is refused, the launcher's own build runs."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

SETTINGS_FILE = "~/.config/n2snassistant.json"
# The choice of no profile: the site's default directory, no extra mounts or ports.
DEFAULT = "default"
VERSION_NAME = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]*")
OPENCODE_EXE = "node_modules/@opencode/cli/bin/opencode.exe"


def state_file() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    return Path(os.path.expanduser(base)) / "n2snassistant.json"


def remembered() -> str:
    try:
        name = json.loads(state_file().read_text(encoding="utf-8")).get("profile")
    except (OSError, ValueError, AttributeError):
        return ""
    return name if isinstance(name, str) else ""


def remember(name: str) -> None:
    file = state_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    temp = file.with_name(file.name + ".tmp")
    temp.write_text(json.dumps({"profile": name}), encoding="utf-8")
    temp.replace(file)


@dataclass
class Profile:
    name: str
    path: str = ""
    ro: list[str] = field(default_factory=list)
    rw: list[str] = field(default_factory=list)
    publish: list[str] = field(default_factory=list)
    host_port: list[str] = field(default_factory=list)
    refused: str = ""


def shown(path: str) -> str:
    """A path as the user writes it: `~/Projects` for one under the home."""
    home = os.path.expanduser("~")
    return "~" + path[len(home) :] if path.startswith(home + "/") else path


def real_home_path(path: str) -> Path:
    """`path` with `~` expanded and `.`/`..` folded, and the home as given
    replaced by its real path; nothing below the home is resolved. A directory
    whose real path differs from this is reached through a symlink."""
    logical = Path(os.path.normpath(os.path.expanduser(path)))
    home_as_given = Path(os.path.normpath(os.path.expanduser("~")))
    if logical.is_relative_to(home_as_given):
        return Path(os.path.expanduser("~")).resolve() / logical.relative_to(home_as_given)
    return logical


def _check_dir(wanted: object) -> tuple[str, str]:
    """(resolved directory, why it is refused)."""
    if not isinstance(wanted, str) or not wanted:
        return "", "dir is not a path"
    # A ".." would hide a symlink before it from the check below.
    if ".." in Path(wanted).parts:
        return "", f"{wanted} has a .. in it; give the directory's real path"
    expanded = Path(os.path.expanduser(wanted))
    home = Path(os.path.expanduser("~")).resolve()
    resolved = expanded.resolve()
    if not expanded.is_absolute():
        return "", "dir is not an absolute path"
    if not resolved.is_dir():
        return "", f"{wanted} is not an existing directory"
    if resolved == home or home not in resolved.parents:
        return "", f"{wanted} is not a directory inside your home"
    if any(part.startswith(".") for part in resolved.relative_to(home).parts):
        return "", f"{wanted} is inside a dot-directory"
    # The launcher reads the profile's dir again itself: a dir reached through
    # a symlink could point elsewhere by then (the sandbox may write its parent).
    if real_home_path(wanted) != resolved:
        return "", f"{wanted} is reached through a symlink; give its real path"
    return str(resolved), ""


def _check(name: str, entry: object, site_cwd: str) -> Profile:
    profile = Profile(name)
    if name == DEFAULT:
        profile.refused = f"the name {DEFAULT} is kept for the site's default directory"
        return profile
    if not isinstance(entry, dict):
        profile.refused = "not an object"
        return profile
    if "dir" in entry:
        profile.path, profile.refused = _check_dir(entry["dir"])
    else:
        profile.path = site_cwd
    for mode in ("ro", "rw"):
        paths = entry.get(mode, [])
        if not isinstance(paths, list) or not all(isinstance(p, str) and p for p in paths):
            profile.refused = profile.refused or f"{mode} is not a list of paths"
            continue
        setattr(profile, mode, paths)
        missing = next((p for p in paths if not os.path.exists(os.path.expanduser(p))), None)
        if missing:
            profile.refused = profile.refused or f"{missing} does not exist"
    for key in ("publish", "host_port"):
        ports = entry.get(key, [])
        # bool is an int in Python; true is not a port.
        if not isinstance(ports, list) or not all(
            (isinstance(p, str) and p) or (isinstance(p, int) and not isinstance(p, bool))
            for p in ports
        ):
            profile.refused = profile.refused or f"{key} is not a list of ports"
            continue
        setattr(profile, key, [str(p) for p in ports])
    return profile


def read_profiles(site_cwd: str, settings_file: str = SETTINGS_FILE) -> tuple[list[Profile], str]:
    """(the profiles, `default` first, then in the file's order; a note about
    the file itself: "" when it is fine or absent)."""
    path = Path(os.path.expanduser(settings_file))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], ""
    except (OSError, ValueError) as e:
        return [], f"{settings_file} cannot be read as JSON ({type(e).__name__})"
    if not isinstance(data, dict):
        return [], f"{settings_file} is not a JSON object"
    if "profiles" in data:
        entries = data["profiles"]
        if not isinstance(entries, dict):
            return [], "profiles is not an object"
        first = data.get("default")
        if isinstance(first, str) and first in entries:
            entries = {first: entries[first], **entries}
    else:
        dirs = data.get("dirs", [data["cwd"]] if "cwd" in data else [])
        if not isinstance(dirs, list):
            return [], "dirs is not a list"
        entries = {os.path.basename(str(d).rstrip("/")) or str(d): {"dir": d} for d in dirs}
    return [_check(name, entry, site_cwd) for name, entry in entries.items()], ""


def opencode_version(versions_dir: str, settings_file: str = SETTINGS_FILE) -> tuple[str, str]:
    """(the OpenCode version the user chose, "" for the launcher's own; why a
    choice was refused, "" when there is none). A broken file is reported by
    read_profiles."""
    try:
        data = json.loads(Path(os.path.expanduser(settings_file)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    if not isinstance(data, dict) or "opencode" not in data:
        return "", ""
    name = data["opencode"]
    if name == DEFAULT:
        return "", ""
    if not versions_dir:
        return "", "this server offers no other OpenCode versions"
    if not isinstance(name, str) or not VERSION_NAME.fullmatch(name):
        return "", "opencode is not a version name"
    exe = Path(versions_dir, name, OPENCODE_EXE)
    if not (exe.is_file() and os.access(exe, os.X_OK)):
        return "", f"OpenCode {name} is not offered on this server"
    return name, ""


def usable(profiles: list[Profile]) -> list[Profile]:
    return [p for p in profiles if not p.refused]


def start_profile(site_cwd: str, settings_file: str = SETTINGS_FILE) -> tuple[Profile | None, str]:
    """(profile, note): the profile a new server starts with (None: the site's
    default directory, with no profile), and why the user's settings gave
    nothing usable ("" when they did, or when there are none)."""
    profiles, note = read_profiles(site_cwd, settings_file)
    ok = usable(profiles)
    last = remembered()
    if last == DEFAULT:
        return None, ""
    if ok:
        return next((p for p in ok if p.name == last), ok[0]), ""
    if not note and profiles:
        note = f"no usable profile ({profiles[0].name}: {profiles[0].refused})"
    return None, note
