"""The user's own settings file, `~/.config/n2snassistant.json`, read when the
server starts and again whenever the landing page asks for the choices (by the
extension, outside the sandbox). Unknown keys are ignored, so a later version
can add settings.

    {"dirs": ["~/Projects", "~/assistant"]}

`dirs` are the directories the sandbox may start in (and mounts read-write);
the first usable one is where a new server starts, and the landing page offers
the others. An entry must be an existing directory under the user's home, not
the home itself and not inside a dot-directory (`~/.ssh`, `~/.config`, ...); a
refused entry is listed with the reason. Without a usable entry the site's
default is used. `cwd` (one directory) is the same as a one-entry `dirs`.

The last directory chosen on the landing page is remembered in
`$XDG_STATE_HOME/n2snassistant.json` (default `~/.local/state`), and a new
server starts there while it is still usable."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

SETTINGS_FILE = "~/.config/n2snassistant.json"


def state_file() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    return Path(os.path.expanduser(base)) / "n2snassistant.json"


def remembered() -> str:
    try:
        path = json.loads(state_file().read_text(encoding="utf-8")).get("cwd")
    except (OSError, ValueError, AttributeError):
        return ""
    return path if isinstance(path, str) else ""


def remember(path: str) -> None:
    file = state_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    temp = file.with_name(file.name + ".tmp")
    temp.write_text(json.dumps({"cwd": path}), encoding="utf-8")
    temp.replace(file)


@dataclass
class Choice:
    wanted: str
    path: str = ""
    refused: str = ""


def shown(path: str) -> str:
    """A path as the user writes it: `~/Projects` for one under the home."""
    home = os.path.expanduser("~")
    return "~" + path[len(home) :] if path.startswith(home + "/") else path


def _check(wanted: object) -> Choice:
    if not isinstance(wanted, str) or not wanted:
        return Choice(str(wanted), refused="not a path")
    choice = Choice(wanted)
    expanded = Path(os.path.expanduser(wanted))
    home = Path(os.path.expanduser("~")).resolve()
    resolved = expanded.resolve()
    if not expanded.is_absolute():
        choice.refused = "not an absolute path"
    elif not resolved.is_dir():
        choice.refused = "not an existing directory"
    elif resolved == home or home not in resolved.parents:
        choice.refused = "not a directory inside your home"
    elif any(part.startswith(".") for part in resolved.relative_to(home).parts):
        choice.refused = "inside a dot-directory"
    else:
        choice.path = str(resolved)
    return choice


def read_choices(settings_file: str = SETTINGS_FILE) -> tuple[list[Choice], str]:
    """(the entries of `dirs`, a note about the file itself: "" when it is fine
    or absent)."""
    path = Path(os.path.expanduser(settings_file))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], ""
    except (OSError, ValueError) as e:
        return [], f"{settings_file} cannot be read as JSON ({type(e).__name__})"
    if not isinstance(data, dict):
        return [], f"{settings_file} is not a JSON object"
    wanted = data.get("dirs", [data["cwd"]] if "cwd" in data else [])
    if not isinstance(wanted, list):
        return [], "dirs is not a list"
    return [_check(w) for w in wanted], ""


def usable(choices: list[Choice]) -> list[Choice]:
    return [c for c in choices if not c.refused]


def start_dir(site_cwd: str, settings_file: str = SETTINGS_FILE) -> tuple[str, str]:
    """(directory, note): where a new server starts, and why the user's
    settings gave nothing usable ("" when they did, or when there are none)."""
    choices, note = read_choices(settings_file)
    ok = usable(choices)
    if ok:
        last = remembered()
        return next((c.path for c in ok if c.path == last), ok[0].path), ""
    if not note and choices:
        note = f"no usable entry in dirs ({choices[0].wanted}: {choices[0].refused})"
    return site_cwd, note
