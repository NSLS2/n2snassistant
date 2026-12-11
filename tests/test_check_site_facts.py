"""Unit tests for scripts/check_site_facts.py.

Every site value here is made up: the tests write their own site files. The
hook checks this file too, so the two made-up internal host names are built
from parts and never appear whole in it. Copied from NSLS2/n2snskills.
"""

import contextlib
import importlib.util
import io
import pathlib
import tempfile
import unittest

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "check_site_facts.py"
_spec = importlib.util.spec_from_file_location("check_site_facts", _SCRIPT)
csf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(csf)

LOGS_HOST = "logs.made-up" + ".nsls2.bnl.gov"
OTHER_HOST = "madeup.nsls2.bnl" + ".local"
SITE_ENV = f"""\
# made-up site data
LOKI_URL=https://{LOGS_HOST}
FLOW_RANGES_LOBS=172.31.64.0/19,198.18.0.0/24,fd00:aa:bb:1::/64
LDAP_BASE=DC=bnl,DC=gov
LDAP_INACTIVE_OU=OU=Retired
LDAP_GROUP_PREFIXES=ex- madeupgrp-
LDAP_ATTR_DEPT=extensionAttribute10
SLACK_TEAM_ID=T0MADEUP42
AZURE_SUBSCRIPTION_ID=00000000-1111-2222-3333-444444444444
"""
SITE_MD = """\
# made-up site prose
The core switch is `zz0999-core-agg-01`, the monitor is `zzmon7` on `Vl9123`,
(`10.250.0.0/16`), groups in `OU=Teams,OU=Made`.
Link-local `169.254.1.1` and documentation `192.0.2.0/24` are not site facts.
"""


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site_dir = pathlib.Path(tmp.name, "_site")
        self.site_dir.mkdir()
        (self.site_dir / "nsls2.env").write_text(SITE_ENV)
        (self.site_dir / "nsls2.md").write_text(SITE_MD)
        self.site = csf.load_site([pathlib.Path(tmp.name, "missing"), self.site_dir])


class WithoutSite(unittest.TestCase):
    def test_only_unlisted_bnl_hosts_are_reported(self):
        self.assertEqual(csf.problems(f"host {OTHER_HOST}"), [OTHER_HOST])
        for line in (
            "LOKI_URL=https://loki.example.nsls2.bnl.gov",
            "TILED_URL=https://example-tiled.nsls2.bnl.gov",
            "LDAP_DCS=exampledc1.bnl.gov exampledc2.bnl.gov",
            "see https://www.bnl.gov/nsls2/schedule/",
            "any host under .nsls2.bnl.gov",
            "10.250.1.1 is not checked without the site files",
        ):
            with self.subTest(line=line):
                self.assertEqual(csf.problems(line), [])

    def test_no_site_directory_means_no_site_check(self):
        self.assertIsNone(csf.load_site([pathlib.Path("/nonexistent/_site")]))


class WithSite(Base):
    def test_site_facts_are_reported(self):
        for line, fact in (
            ("an address inside a site range: 10.250.3.4", "10.250.3.4"),
            ("a smaller range inside one: 172.31.70.0/24", "172.31.70.0/24"),
            ("an IPv6 range: fd00:aa:bb:1::/64", "fd00:aa:bb:1::/64"),
            ("copied from NeDi: IP:172.31.70.5 Linux madeup", "172.31.70.5"),
            (
                "seven groups and a trailing ::: fd00:aa:bb:1:2:3:4::",
                "fd00:aa:bb:1:2:3:4::",
            ),
            (
                "the same with a prefix: fd00:aa:bb:1:2:3:4::/112",
                "fd00:aa:bb:1:2:3:4::/112",
            ),
            ("USERS = 'OU=Teams,OU=Made,DC=bnl,DC=gov'", "ou=teams"),
            ("inactive accounts are in OU=Retired", "ou=retired"),
            ("LDAP_GROUP_PREFIXES=ex- madeupgrp-", "madeupgrp-"),
            ("a group named madeupgrp-ops", "madeupgrp-"),
            ("at the end of a sentence: 10.250.3.4.", "10.250.3.4"),
            ("department is extensionAttribute10", "extensionattribute10"),
            ("uplink to zz0999-core-agg-01", "zz0999-core-agg-01"),
            ("served-by: zzmon7", "zzmon7"),
            ("a host zzmon7.example.org", "zzmon7"),
            ("VLAN Vl9123", "vl9123"),
            ("team T0MADEUP42", "t0madeup42"),
            (
                "subscription 00000000-1111-2222-3333-444444444444",
                "00000000-1111-2222-3333-444444444444",
            ),
            (f"https://{LOGS_HOST}", LOGS_HOST),
        ):
            with self.subTest(line=line):
                self.assertIn(fact, [f.lower() for f in csf.problems(line, self.site)])

    def test_made_up_and_generic_values_pass(self):
        for line in (
            "documentation ranges 192.0.2.1, 198.51.100.0/25 and 2001:db8::/32",
            "a broader range is not inside a site one: 10.0.0.0/8",
            "link-local 169.254.1.1",
            "an attribute that is not mapped: extensionAttribute1",
            "a longer device name: zz0999-core-agg-01b",
            "another host: zzmon77",
            "a word on the allow list: python3",
        ):
            with self.subTest(line=line):
                self.assertEqual(csf.problems(line, self.site), [])


class Main(Base):
    def run_on(self, text, site_dirs):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp, "file.md")
            path.write_text(text)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = csf.main([str(path)], site_dirs)
        return code, err.getvalue().replace(str(path), "file.md")

    def test_a_clean_file_passes(self):
        self.assertEqual(self.run_on("nothing here\n", [self.site_dir]), (0, ""))

    def test_each_match_is_reported_with_its_line(self):
        self.assertEqual(
            self.run_on("ok\nhost 10.250.0.9\n", [self.site_dir]),
            (1, "file.md:2: site fact '10.250.0.9'\n"),
        )
