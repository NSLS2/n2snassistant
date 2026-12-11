#!/usr/bin/env python3
"""Refuse NSLS-II site facts in files of this public repository.

Usage: check_site_facts.py FILE...

Internal hosts, address ranges, directory layout and device names belong in the
site's deployment configuration, never here, so this script holds no site facts
itself. Copied from NSLS2/n2snskills (scripts/check_site_facts.py). It makes two
checks:

- Everywhere (also in CI): a host under .bnl.gov or .bnl.local passes only if it
  has an "example" label or is in ALLOWED_HOSTS (public pages), so a new real
  host name needs a reviewed change to that list.
- Where the deployed site files of the NSLS-II skills can be read
  (/etc/opencode/skills/_site/ on an NSLS-II host): every address inside a range
  the site files name, and every host, directory name, attribute mapping, ID or
  device name they hold, is refused. Without them this check is skipped.

Use made-up values: documentation address ranges (192.0.2.0/24, 198.51.100.0/24,
203.0.113.0/24, 2001:db8::/32) and names under example.nsls2.bnl.gov.

Exits non-zero and prints one line per match.
"""

import ipaddress
import pathlib
import re
import sys

SITE_DIRS = [pathlib.Path("/etc/opencode/skills/_site")]
HOST = re.compile(r"\b[a-z0-9][a-z0-9.-]*\.bnl\.(?:gov|local)\b", re.IGNORECASE)
ALLOWED_HOSTS = {
    # public pages
    "www.bnl.gov",
    "intranet.bnl.gov",
    "nsls2.bnl.gov",
}
ADDRESS = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})(?:/(\d{1,2}))?(?!\w|\.\d)")
IPV6 = re.compile(r"(?<![\w:])([0-9a-f]{1,4}(?::[0-9a-f]{0,4}){2,8})(?:/(\d{1,3}))?", re.IGNORECASE)
# Values in the site files that are facts in their own right: directory names,
# attribute numbers, IDs, group prefixes and device names (a word with digits
# and at least two dashes).
FACT = re.compile(
    r"\b(?:OU|CN)=[^,`|\n]+"
    r"|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
    r"|\b[a-z]+[0-9]+[a-z0-9]*(?:-[a-z0-9]+){2,}\b",
    re.IGNORECASE,
)
# Names with a digit (hosts, data source IDs, VLANs, port channels) in the
# site files: in code spans of the .md file, values of the .env file and the
# .json files. Words of that shape that are not site facts are in ALLOWED_WORDS.
DIGIT_WORD = re.compile(r"\b[A-Za-z][A-Za-z0-9_-]*[0-9][A-Za-z0-9_-]*\b")
CODE_SPAN = re.compile(r"`([^`\n]+)`")
ALLOWED_WORDS = {
    # project and tool names
    "nsls2",
    "n2sn",
    "nsls2api",
    "nsls2api_url",
    "n2c-token",
    "n2sn_creds_dir",
    "n2sn-obs-token",
    "nsls2_banner",
    "opencode2",
    "bwopencode2",
    "python3",
    "base64",
    "sha256",
    "err401",
    "rh-10",
    # beamline and building names from public sources, generic interface names
    "xf08id",
    "lob1",
    "eno1",
    "et10",
    "et11",
    "ethernet1",
    "f000",
}
# Only in the .env file, where each is the value of a key: the attribute numbers
# in use, workspace IDs and group prefixes.
ENV_FACT = re.compile(
    r"=(extensionAttribute\d+|[A-Z][A-Z0-9]{8,11})$|(?<=[= ,])([a-z0-9]{6,}-)(?=[ ,]|$)",
    re.MULTILINE,
)


def network(text, prefix):
    try:
        return ipaddress.ip_network(f"{text}/{prefix}" if prefix else text, strict=False)
    except ValueError:
        return None


DOCUMENTATION = [
    ipaddress.ip_network(n)
    for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
]


def real(net):
    """False for loopback, link-local, multicast, unspecified and documentation addresses."""
    if net.is_loopback or net.is_link_local or net.is_multicast or net.is_unspecified:
        return False
    return not any(net.version == d.version and net.subnet_of(d) for d in DOCUMENTATION)


def load_site(dirs=SITE_DIRS):
    """Ranges and words named by the first site directory that exists, or None."""
    for d in dirs:
        files = sorted(d.glob("*")) if d.is_dir() else []
        if not files:
            continue
        nets, words = set(), set()
        for path in files:
            text = path.read_text(encoding="utf-8", errors="replace")
            for pattern in (ADDRESS, IPV6):
                for m in pattern.finditer(text):
                    net = network(m[1], m[2])
                    if net and real(net) and net.prefixlen >= (16 if net.version == 4 else 32):
                        nets.add(net)
            words |= {m.group(0).strip().lower() for m in FACT.finditer(text)}
            if path.suffix == ".env":
                words |= {(m[1] or m[2]).lower() for m in ENV_FACT.finditer(text)}
            words |= {h.lower() for h in HOST.findall(text)}
            if path.suffix == ".md":
                named = " ".join(CODE_SPAN.findall(text))
            elif path.suffix == ".env":
                named = " ".join(
                    line.partition("=")[2] for line in text.splitlines() if not line.startswith("#")
                )
            else:
                named = text
            words |= {
                w.lower()
                for w in DIGIT_WORD.findall(named)
                if len(w) >= 4 and not re.fullmatch(r"extensionattribute\d+", w.lower())
            }
        return nets, words - ALLOWED_HOSTS - ALLOWED_WORDS
    return None


def problems(line, site=None):
    found = []
    for m in HOST.finditer(line):
        host = m.group(0).lower()
        if host not in ALLOWED_HOSTS and not any(
            label.startswith("example") for label in host.split(".")
        ):
            found.append(m.group(0))
    if site:
        nets, words = site
        for pattern in (ADDRESS, IPV6):
            for m in pattern.finditer(line):
                net = network(m[1], m[2])
                if net and any(net.version == n.version and net.subnet_of(n) for n in nets):
                    found.append(m.group(0))
        lower = line.lower()
        found += [
            w
            for w in words
            # a group prefix (ending in -) is followed by the rest of a name
            if re.search(
                r"(?<![\w.-])" + re.escape(w) + ("" if w.endswith("-") else r"(?![\w-])"),
                lower,
            )
        ]
    return found


def main(paths, site_dirs=SITE_DIRS):
    site = load_site(site_dirs)
    failed = 0
    for path in paths:
        with open(path, encoding="utf-8", errors="replace") as f:
            for number, line in enumerate(f, 1):
                for match in problems(line, site):
                    print(f"{path}:{number}: site fact {match!r}", file=sys.stderr)
                    failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
