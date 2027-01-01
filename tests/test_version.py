"""Packaging hygiene: the package's in-code version matches pyproject.toml.

Catches the classic release-cut drift (version bumped in one place only).
Plain re parse — no tomllib, so it stays compatible down to py3.9.
"""

import pathlib
import re
import unittest

from opencode_deck import __version__


class TestVersion(unittest.TestCase):
    def test_version_matches_pyproject(self):
        text = (pathlib.Path(__file__).resolve().parent.parent
                / "pyproject.toml").read_text()
        m = re.search(r'^version = "([^"]+)"', text, re.MULTILINE)
        self.assertIsNotNone(m, "no version line in pyproject.toml")
        self.assertEqual(m.group(1), __version__)


if __name__ == "__main__":
    unittest.main()
