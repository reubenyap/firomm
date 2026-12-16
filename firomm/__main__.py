import argparse
import sys
from pathlib import Path

from firomm.offline import enforce


def main():
    enforce()
    from PySide6.QtCore import QStandardPaths
    from PySide6.QtWidgets import QApplication, QMessageBox

    from firomm.ui import Window
    from firomm.venues import local_path
    from firomm.worker import Worker

    parser = argparse.ArgumentParser(
        description="FIRO paper desk with opt-in MEXC and NonKYC spot trading"
    )
    parser.add_argument("--profile", help="Local profile directory")
    args = parser.parse_args()
    app = QApplication([sys.argv[0]])
    app.setApplicationName("FIRO Paper Desk")
    try:
        path = args.profile
        if path is None:
            path = QStandardPaths.writableLocation(QStandardPaths.AppLocalDataLocation)
        # Path("") would select the current directory.
        if not path.strip():
            raise ValueError("No local application directory")
        profile = local_path(Path(path) / "desk.sqlite").parent
    except (ValueError, OSError):
        QMessageBox.critical(
            None,
            "FIRO Paper Desk   /   Profile unavailable",
            "Cannot open the profile path. Check folder permissions and use a local folder "
            "without symbolic links or junctions. Restart with --profile to select another folder.",
        )
        return 2
    worker = Worker(profile)
    window = Window(worker)
    worker.start()
    window.show()
    try:
        return app.exec()
    finally:
        worker.close()


if __name__ == "__main__":
    sys.exit(main())
