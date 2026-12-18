"""Profile validation happens before the worker or desk starts."""

import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from firomm.__main__ import main
from tools import build_release


class StartupTests(unittest.TestCase):
    def test_packaging_checks_the_tag_before_building_with_or_without_signing(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "pyproject.toml").write_text('[project]\nversion = "0.6.0"\n', encoding="utf8")
        with (
            patch.object(build_release, "ROOT", root),
            patch.dict(os.environ, GITHUB_REF_TYPE="tag", GITHUB_REF_NAME="v0.6.1"),
            patch.object(build_release, "TemporaryDirectory", side_effect=AssertionError),
        ):
            for signing in ("true", "false"):
                with (
                    self.subTest(signing=signing),
                    patch.dict(os.environ, SIGNPATH_ENABLED=signing),
                    self.assertRaisesRegex(SystemExit, r"v0\.6\.0"),
                ):
                    build_release.main()
            os.environ["GITHUB_REF_NAME"] = "v0.6.0"
            self.assertEqual(build_release.release_version(), "0.6.0")
            os.environ.update(GITHUB_REF_TYPE="branch", GITHUB_REF_NAME="main")
            self.assertEqual(build_release.release_version(), "0.6.0")

    def test_smoke_mode_requires_a_fresh_profile_and_usable_desk(self):
        profile = Path(self.enterContext(TemporaryDirectory())).resolve() / "smoke"
        command = [sys.executable, "-m", "firomm", "--smoke-test", "--profile", profile]
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
        subprocess.run(command, env=env, check=True, timeout=30)
        self.assertTrue(build_release.profile_ready(profile / "desk.sqlite"))
        self.assertEqual(subprocess.run(command, check=False, env=env, timeout=30).returncode, 2)

    def test_new_name_uses_the_original_profile_for_keys_and_pending_orders(self):
        parent = Path(self.enterContext(TemporaryDirectory())).resolve()
        with (
            patch("sys.argv", ["firomm"]),
            patch("firomm.__main__.enforce"),
            patch("PySide6.QtWidgets.QApplication") as qt,
            patch("PySide6.QtCore.QStandardPaths.writableLocation") as location,
            patch("firomm.ui.Window"),
            patch("firomm.worker.Worker") as worker,
        ):
            app = qt.return_value
            location.side_effect = lambda _: str(parent / app.setApplicationName.call_args.args[0])
            main()
        worker.assert_called_once_with(parent / "FIRO Paper Desk")
        app.setApplicationName.assert_called_with("Firo Market Maker")
        app.setApplicationDisplayName.assert_called_with("Firo Market Maker")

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
