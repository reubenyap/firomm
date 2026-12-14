import argparse
import sys
from pathlib import Path

from firomm.offline import enforce


def main():
    enforce()
    from PySide6.QtCore import QStandardPaths
    from PySide6.QtWidgets import QApplication

    from firomm.ui import Window
    from firomm.venues import local_path
    from firomm.worker import Worker

    parser = argparse.ArgumentParser(description="Offline FIRO paper desk")
    parser.add_argument("--profile", type=Path, help="Local profile directory")
    args = parser.parse_args()
    app = QApplication([sys.argv[0]])
    app.setApplicationName("FIRO Paper Desk")
    path = args.profile or Path(QStandardPaths.writableLocation(QStandardPaths.AppLocalDataLocation))
    worker = Worker(local_path(path / "desk.sqlite").parent)
    window = Window(worker)
    worker.start()
    window.show()
    try:
        return app.exec()
    finally:
        worker.close()


if __name__ == "__main__":
    sys.exit(main())
