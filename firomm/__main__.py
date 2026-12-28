import argparse
import sys
from pathlib import Path

from firomm import APP_NAME
from firomm.offline import enforce


def main():
    enforce()
    from PySide6.QtCore import QStandardPaths, QTimer
    from PySide6.QtWidgets import QApplication, QMessageBox

    from firomm.theme import icons_ready
    from firomm.ui import Window
    from firomm.venues import local_path
    from firomm.worker import Worker

    parser = argparse.ArgumentParser(
        prog="FiroMM", description=f"{APP_NAME} for FIRO/USDT spot trading on MEXC, NonKYC and Biconomy"
    )
    parser.add_argument("--profile", help="Local profile directory")
    parser.add_argument("--smoke-test", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    app = QApplication([sys.argv[0]])
    app.setApplicationDisplayName(APP_NAME)
    try:
        path = args.profile
        if args.smoke_test and not path:
            return 2
        if path is None:
            # Qt derives this path from the application name. Keep the original
            # profile so an upgrade cannot lose track of real orders or keys.
            app.setApplicationName("FIRO Paper Desk")
            path = QStandardPaths.writableLocation(QStandardPaths.AppLocalDataLocation)
        app.setApplicationName(APP_NAME)
        # Path("") would select the current directory.
        if not path.strip():
            raise ValueError("No local application directory")
        profile = local_path(Path(path) / "desk.sqlite").parent
        if args.smoke_test and profile.exists():
            return 2
    except (ValueError, OSError):
        if args.smoke_test:
            return 2
        QMessageBox.critical(
            None,
            f"{APP_NAME}   /   Profile unavailable",
            "Cannot open the profile path. Check folder permissions and use a local folder "
            "without symbolic links or junctions. Restart with --profile to select another folder.",
        )
        return 2
    worker = Worker(profile)
    window = Window(worker)
    worker.start()
    window.show()
    try:
        if args.smoke_test:
            # Verify that the packaged app opens real trading without arming it.
            ready = False

            def check_setup():
                nonlocal ready
                if window.view is None:
                    return
                ticket = window.real_dialog
                ready = (
                    window.view.status == "Ready"
                    and window.windowTitle().startswith(APP_NAME)
                    and icons_ready()
                    and ticket is not None
                    and ticket.venue == "MEXC"
                    and ticket.setup.forward.isVisible()
                    and ticket.setup.forward.isEnabled()
                    and ticket.keys.isVisible()
                    and not ticket.preview.isVisible()
                    and not ticket.permission.isVisible()
                    and not ticket.start.isVisible()
                    and ticket.control is None
                )
                app.exit(0 if ready else 1)

            timer = QTimer(window)
            timer.timeout.connect(check_setup)
            timer.start(100)
            QTimer.singleShot(20000, lambda: app.exit(1))
        result = app.exec()
        return 1 if args.smoke_test and not ready else result
    finally:
        worker.close()


if __name__ == "__main__":
    sys.exit(main())
