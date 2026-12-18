"""Generate the shared release notices offline on the Windows build runner."""

import platform
import subprocess
import sys
import tomllib
from importlib.metadata import distribution
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYTHON_LICENSE = Path(sys.base_prefix) / "LICENSE.txt"

# Relative to each locked wheel's .dist-info directory. A moved or missing
# license must stop the release so the new package can be reviewed.
WHEEL_LICENSES = {
    "cffi": ("licenses/LICENSE",),
    "cryptography": ("licenses/LICENSE", "licenses/LICENSE.APACHE", "licenses/LICENSE.BSD"),
    "protobuf": ("LICENSE",),
    "pyinstaller": ("licenses/COPYING.txt",),
    "pyinstaller-hooks-contrib": ("licenses/LICENSE",),
    "websockets": ("licenses/LICENSE",),
}


def qt_notice(name):
    package = distribution(name)
    if package.version != "6.12.1":
        raise ValueError("Review the bundled Qt component notices before upgrading Qt.")
    expression = package.metadata.get("License-Expression")
    if expression != "LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only":
        raise ValueError(f"Review the Qt license for {name}.")
    return f"{package.name} {package.version}    {expression}"


def main(commit):
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf8"))["project"]["version"]
    header = f"""Firo Market Maker {version}
Third-party notices

These notices accompany the portable Windows x64 and macOS arm64 builds.
The project source, locked dependency versions and build instructions are at
https://github.com/reubenyap/firomm/tree/{commit}

The following texts come from CPython and the project's locked Python
packages, including build tools. Native libraries and platform components
may have additional notices. See the upstream projects for their sources.

Qt for Python
{qt_notice("PySide6-Essentials")}
{qt_notice("shiboken6")}
Qt for Python Team
https://code.qt.io/cgit/pyside/pyside-setup.git/
https://doc.qt.io/qtforpython
https://doc.qt.io/qt-6/licenses-used-in-qt.html
https://github.com/qt/qtbase/tree/v6.12.1
https://github.com/pyside/pyside-setup/tree/v6.12.1

Qt Core includes double-conversion 3.4.0 (BSD-3-Clause).
Copyright 2006-2012, the V8 project authors. All rights reserved.
https://github.com/qt/qtbase/tree/v6.12.1/src/3rdparty/double-conversion

Qt GUI includes HarfBuzz-NG 15.1.0 (MIT).
https://github.com/qt/qtbase/tree/v6.12.1/src/3rdparty/harfbuzz-ng

Other upstream components
https://github.com/openssl/openssl
https://github.com/libffi/libffi
https://sqlite.org/

The GNU General Public License, version 3, is included below.
"""
    licenses = {f"CPython-{platform.python_version()}/LICENSE.txt": PYTHON_LICENSE.read_text("utf8")}
    notices = Path(__file__).with_name("notices")
    licenses["double-conversion-3.4.0/LICENSE"] = (notices / "double-conversion.txt").read_text("utf8")
    licenses["harfbuzz-ng-15.1.0/COPYING"] = (notices / "harfbuzz-ng.txt").read_text("utf8")
    for name, paths in WHEEL_LICENSES.items():
        package = distribution(name)
        for path in paths:
            licenses[f"{name}-{package.version}/{Path(path).name}"] = package.read_text(path)

    texts = [header]
    separator = "=" * 72
    gpl = ("GNU General Public License, version 3", (ROOT / "LICENSE").read_text("utf8"))
    for label, text in [gpl, *sorted(licenses.items(), key=lambda entry: entry[0].lower())]:
        if not text or not text.strip():
            raise ValueError(f"Missing license text for {label}.")
        texts.append(f"{separator}\n{label}\n{separator}\n\n{text}\n")

    output = ROOT / "dist" / "THIRD-PARTY-NOTICES.txt"
    output.parent.mkdir(exist_ok=True)
    output.write_text("\n".join(texts), encoding="utf8", newline="\n")


if __name__ == "__main__":
    main(subprocess.check_output(["git", "rev-parse", "--verify", "HEAD"], cwd=ROOT, text=True).strip())
