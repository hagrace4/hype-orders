import os
import re
import tempfile
import unittest
from pathlib import Path

from hypeorders.version import __version__, read_version

ROOT = Path(__file__).resolve().parent.parent


class VersionTests(unittest.TestCase):
    def test_version_file_is_semver(self):
        self.assertRegex((ROOT / "VERSION").read_text().strip(), r"^\d+\.\d+\.\d+$")

    def test_package_version_matches_file(self):
        self.assertEqual(__version__, (ROOT / "VERSION").read_text().strip())

    def test_changelog_has_section_for_version(self):
        ver = (ROOT / "VERSION").read_text().strip()
        self.assertRegex((ROOT / "CHANGELOG.md").read_text(), rf"(?m)^## \[{re.escape(ver)}\] - \d{{4}}-\d{{2}}-\d{{2}}$")

    def test_missing_file_is_unknown_not_crash(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(read_version(os.path.join(d, "nope")), "0.0.0+unknown")

    def test_pyproject_version_matches_file(self):
        import tomllib
        project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
        self.assertEqual(project["version"], (ROOT / "VERSION").read_text().strip())
