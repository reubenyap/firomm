"""Ensure Windows generates the notices shared by both desktop downloads."""

import unittest
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools import release_notices


class ReleaseNoticeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "pyproject.toml").write_text('[project]\nversion = "1.2.3"\n', encoding="utf8")
        (root / "LICENSE").write_text("Project GPL text", encoding="utf8")
        python_license = root / "LICENSE.txt"
        python_license.write_text("Python license text", encoding="utf8")
        self.enterContext(patch.object(release_notices, "ROOT", root))
        self.enterContext(patch.object(release_notices, "PYTHON_LICENSE", python_license))
        self.commit = "a" * 64
        self.output = root / "dist" / "THIRD-PARTY-NOTICES.txt"

    def test_includes_versioned_sources_and_license_texts(self):
        release_notices.main(self.commit)
        text = self.output.read_text(encoding="utf8")
        self.assertIn("Firo Market Maker 1.2.3", text)
        self.assertIn(f"https://github.com/reubenyap/firomm/tree/{self.commit}", text)
        self.assertIn("Project GPL text", text)
        self.assertIn("Python license text", text)
        for name in ("PySide6_Essentials", "shiboken6"):
            self.assertIn(f"{name} {version(name)}", text)
        for name in ("cffi", "protobuf", "pyinstaller", "pyinstaller-hooks-contrib", "websockets"):
            self.assertIn(f"{name}-{version(name)}/", text)
        for filename in ("LICENSE", "LICENSE.APACHE", "LICENSE.BSD"):
            self.assertIn(f"cryptography-{version('cryptography')}/{filename}\n", text)
        self.assertIn("double-conversion-3.4.0/LICENSE", text)
        self.assertIn("Copyright 2006-2011, the V8 project authors.", text)
        self.assertIn("harfbuzz-ng-15.1.0/COPYING", text)
        self.assertIn("HarfBuzz is licensed", text)
        self.assertNotIn(str(self.output.parent.parent), text)

    def test_missing_wheel_license_stops_release(self):
        with (
            patch.object(release_notices, "WHEEL_LICENSES", {"cryptography": ("missing",)}),
            self.assertRaisesRegex(ValueError, "cryptography.*missing"),
        ):
            release_notices.main(self.commit)
        self.assertFalse(self.output.exists())

    def test_changed_qt_terms_require_review(self):
        with patch.object(release_notices, "distribution") as package:
            package.return_value.version = "6.12.1"
            package.return_value.metadata = {"License-Expression": "LicenseRef-Changed"}
            with self.assertRaisesRegex(ValueError, "PySide6-Essentials"):
                release_notices.main(self.commit)
        self.assertFalse(self.output.exists())
