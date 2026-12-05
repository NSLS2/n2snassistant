"""The user's own settings file, `~/.config/n2snassistant.json`, read once when
the server starts (by the extension, outside the sandbox). Unknown keys are
ignored, so a later version can add settings.

    {"cwd": "~/Projects"}

`cwd` is the directory the sandbox starts in (and mounts read-write). It must
be an existing directory under the user's home, not the home itself and not
inside a dot-directory (`~/.ssh`, `~/.config`, ...); otherwise the site's
default is used and the reason is reported on the landing page."""

from __future__ import annotations

import json
import os
from pathlib import Path

SETTINGS_FILE = "~/.config/n2snassistant.json"


def choose_cwd(site_cwd: str, settings_file: str = SETTINGS_FILE) -> tuple[str, str]:
    """(directory, note): the directory to start in, and why the user's
    setting was not used ("" when it was, or when there is none)."""
    path = Path(os.path.expanduser(settings_file))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return site_cwd, ""
    except (OSError, ValueError) as e:
        return site_cwd, f"{settings_file} cannot be read as JSON ({type(e).__name__})"
    if not isinstance(data, dict):
        return site_cwd, f"{settings_file} is not a JSON object"
    if "cwd" not in data:
        return site_cwd, ""
    wanted = data["cwd"]
    if not isinstance(wanted, str) or not wanted:
        return site_cwd, "cwd is not a path"
    expanded = Path(os.path.expanduser(wanted))
    home = Path(os.path.expanduser("~")).resolve()
    resolved = expanded.resolve()
    if not expanded.is_absolute():
        refused = "not an absolute path"
    elif not resolved.is_dir():
        refused = "not an existing directory"
    elif resolved == home or home not in resolved.parents:
        refused = "not a directory inside your home"
    elif any(part.startswith(".") for part in resolved.relative_to(home).parts):
        refused = "inside a dot-directory"
    else:
        return str(resolved), ""
    return site_cwd, f"cwd {wanted} was refused: {refused}"
