"""Profile validation happens before the worker or desk starts."""

import os
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from firomm.__main__ import main
from tools import build_release


class StartupTests(unittest.TestCase):
    def test_release_tag_must_match_even_when_unsigned(self):
        version = tomllib.loads((build_release.ROOT / "pyproject.toml").read_text(encoding="utf8"))[
            "project"
        ]["version"]
        build_release.check_release_tag(f"v{version}")
        for tag in (version, f"v{version}0", f"v{version}-rc"):
            with (
                self.subTest(tag=tag),
                patch.dict(os.environ, SIGNPATH_ENABLED="false", RELEASE_TAG=tag),
                patch.object(build_release.platform, "machine") as machine,
                self.assertRaisesRegex(SystemExit, "Expected release tag"),
            ):
                build_release.main()
            machine.assert_not_called()

    def test_smoke_mode_requires_a_fresh_profile_and_usable_desk(self):
        profile = Path(self.enterContext(TemporaryDirectory())).resolve() / "smoke"
        command = [sys.executable, "-m", "firomm", "--smoke-test", "--profile", profile]
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
        subprocess.run(command, env=env, check=True, timeout=30)
        self.assertTrue(build_release.profile_ready(profile / "desk.sqlite"))
        self.assertEqual(subprocess.run(command, check=False, env=env, timeout=30).returncode, 2)

    def assert_rejected(self, *args):
        with (
            patch("sys.argv", ["firomm", *args]),
            patch("firomm.__main__.enforce"),
            patch("firomm.ui.Window") as desk,
            patch("PySide6.QtWidgets.QApplication"),
            patch("PySide6.QtWidgets.QMessageBox.critical") as error,
            patch("firomm.worker.Worker") as worker,
        ):
            self.assertEqual(main(), 2)
        worker.assert_not_called()
        desk.assert_not_called()
        error.assert_called_once()
        message = error.call_args.args[2]
        self.assertIn("--profile", message)
        self.assertIn("junctions", message)
        return message

    def test_linked_profile_is_refused_before_creating_files(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        target, linked = root / "target", root / "linked"
        target.mkdir()
        if os.name == "nt":
            from _winapi import CreateJunction

            CreateJunction(str(target), str(linked))
        else:
            linked.symlink_to(target, target_is_directory=True)
        self.assert_rejected("--profile", str(linked / "nested"))
        self.assertEqual(list(target.iterdir()), [])

    def test_unavailable_profile_has_safe_error_and_no_fallback(self):
        with patch("firomm.venues.local_path", side_effect=PermissionError("private path")):
            self.assertNotIn("private path", self.assert_rejected("--profile", "private path"))
        with patch("PySide6.QtCore.QStandardPaths.writableLocation", return_value=""):
            self.assert_rejected()

    def test_blank_profile_never_selects_the_working_directory_or_default(self):
        with (
            patch("PySide6.QtCore.QStandardPaths.writableLocation") as default,
            patch("firomm.venues.local_path") as local,
        ):
            for value in ("", "  ", "\t"):
                with self.subTest(profile=value):
                    self.assert_rejected("--profile", value)
            default.assert_not_called()
            local.assert_not_called()
