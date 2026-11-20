"""Pins publish_prefix to values computed with the shell function
`net_publish_prefix` in n2snscripts lib/bwrap_sandbox_lib.sh:

    printf '%s' "$uid" | sha256sum | cut -c1-4  -> v
    127.$((1 + (v >> 8) % 254)).$((v & 255))
"""

import pytest

from n2snassistant.publish import publish_address, publish_prefix


@pytest.mark.parametrize(
    ("uid", "prefix"),
    [
        (0, "127.96.236"),
        (1000, "127.65.81"),
        (12345, "127.90.148"),
        (65534, "127.5.247"),
        (500123, "127.54.27"),
    ],
)
def test_publish_prefix_matches_shell(uid, prefix):
    assert publish_prefix(uid) == prefix


def test_publish_address_session_one(monkeypatch):
    monkeypatch.delenv("N2SNASSISTANT_PUBLISH_ADDRESS", raising=False)
    assert publish_address(1000) == "127.65.81.1"
    assert publish_address(1000, session=3) == "127.65.81.3"


def test_first_octet_never_zero():
    for uid in range(0, 3000):
        h1 = int(publish_prefix(uid).split(".")[1])
        assert 1 <= h1 <= 254
