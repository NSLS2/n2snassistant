"""The per-user loopback address the bwopencode2 sandbox publishes on.

`bwopencode2 --serve` publishes the OpenCode web server on `127.H1.H2.1:PORT`,
where `H1.H2` come from a hash of the uid (`net_publish_prefix` in
n2snscripts `lib/bwrap_sandbox_lib.sh`):

    hex = sha256(str(uid)); v = int(hex[0:4], 16)
    H1 = 1 + (v >> 8) % 254     (1-254, so 127.0.x.x is never used)
    H2 = v & 255

The proxy handler connects there, so the same function is kept here. Any change
to the shell function has to be mirrored; `tests/test_publish.py` pins the
values for a few uids computed with the shell version.
"""

from __future__ import annotations

import hashlib
import os


def publish_prefix(uid: int | None = None) -> str:
    """Return `127.H1.H2` for `uid` (the current user by default)."""
    if uid is None:
        uid = os.getuid()
    digest = hashlib.sha256(str(uid).encode("ascii")).hexdigest()
    v = int(digest[0:4], 16)
    return f"127.{1 + (v >> 8) % 254}.{v & 255}"


def publish_address(uid: int | None = None, session: int = 1) -> str:
    """Return `127.H1.H2.S`; `--serve` always uses session 1.

    `N2SNASSISTANT_PUBLISH_ADDRESS` overrides the result, for development on a
    machine where only 127.0.0.1 is configured on the loopback interface
    (macOS) and the fake launcher listens there."""
    override = os.environ.get("N2SNASSISTANT_PUBLISH_ADDRESS")
    if override:
        return override
    return f"{publish_prefix(uid)}.{session}"
