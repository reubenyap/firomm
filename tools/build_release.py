"""Build a native desktop ZIP and launch a fresh extraction before publishing it."""

import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tomllib
from contextlib import closing
from importlib.metadata import distribution
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]

# The spec lives in an isolated build directory. PyInstaller runs from the repository root.
SPEC = """
import sys
import tomllib
from pathlib import Path

src = Path.cwd() / "firomm"
version = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf8"))["project"]["version"]
resource = None
a = Analysis(
    [str(src / "__main__.py")],
    datas=[(str(Path.cwd() / "LICENSE"), "."),
           (str(Path(SPECPATH) / "notices"), "notices"),
           (str(src / "presets.v1.json"), "firomm"),
           (str(src / "fixtures/spot.v1.json"), "firomm/fixtures")],
    excludes=["PySide6.QtNetwork"],
)
if sys.platform == "win32":
    from PyInstaller.utils.win32 import versioninfo as vi

    # The unused TUIO touch plugin pulls in a native network DLL.
    skip = ("qtuiotouchplugin.dll", "qt6network.dll")
    a.binaries = [row for row in a.binaries if not row[0].lower().endswith(skip)]

    # SignPath checks the product name and version on the executable itself.
    parts = tuple(map(int, version.split(".")))
    if len(parts) != 3 or not all(0 <= part <= 65535 for part in parts):
        raise ValueError("Windows builds require three 16-bit version components.")
    fixed = (*parts, 0)
    strings = vi.StringTable("040904B0", [
        vi.StringStruct("ProductName", "FIRO Paper Desk"),
        vi.StringStruct("ProductVersion", version),
        vi.StringStruct("FileDescription", "FIRO Paper Desk"),
        vi.StringStruct("FileVersion", version),
        vi.StringStruct("OriginalFilename", "FiroPaper.exe"),
    ])
    resource = vi.VSVersionInfo(
        vi.FixedFileInfo(filevers=fixed, prodvers=fixed),
        [vi.StringFileInfo([strings]), vi.VarFileInfo([vi.VarStruct("Translation", [1033, 1200])])],
    )
exe = EXE(PYZ(a.pure), a.scripts, name="FiroPaper", console=False, exclude_binaries=True, version=resource)
app = COLLECT(exe, a.binaries, a.datas, name="FiroPaper")
if sys.platform == "darwin":
    BUNDLE(app, name="FiroPaper.app", version=version, bundle_identifier="com.github.reubenyap.firomm")
"""


def check_release_tag(tag):
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf8"))["project"]["version"]
    if tag != f"v{version}":
        raise SystemExit(f"Expected release tag v{version}, got {tag!r}.")


def collect_notices(folder):
    folder.mkdir()
    base = Path(sys.base_prefix)
    python_license = base / "LICENSE.txt"
    if not python_license.is_file():
        python_license = (
            base / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "LICENSE.txt"
        )
    shutil.copyfile(python_license, folder / "Python-LICENSE.txt")
    # Keep installed wheel notices with their package and exact version.
    for name in (
        "PySide6-Essentials",
        "shiboken6",
        "cryptography",
        "cffi",
        "pycparser",
        "protobuf",
        "websockets",
        "pyinstaller",
    ):
        dist = distribution(name)
        target = folder / f"{name}-{dist.version}"
        target.mkdir()
        for path in dist.files or ():
            if len(path.parts) < 2 or not path.parts[0].endswith(".dist-info") or ".." in path.parts:
                continue
            # Wheel license directories can contain arbitrarily named texts
            # and nested notices. Preserve their layout and legacy root files.
            if (
                path.parts[1] == "licenses"
                or path.name == "METADATA"
                or path.name.upper().startswith(("LICENSE", "COPYING", "NOTICE"))
            ):
                destination = target.joinpath(*path.parts[1:])
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(dist.locate_file(path), destination)
        if not (target / "METADATA").is_file():
            raise RuntimeError(f"Missing package metadata for {name}.")


def profile_ready(database):
    if not database.is_file():
        return False
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"journal", "checkpoint", "seen"} <= tables:
                return False
            if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise RuntimeError("Packaged profile failed SQLite validation.")
            return True
    except sqlite3.OperationalError as exc:
        if exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        return False


def smoke_test(executable, profile):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    subprocess.run(
        [executable, "--profile", profile, "--smoke-test"],
        cwd=profile.parent,
        env=env,
        timeout=30,
        check=True,
    )
    if not profile_ready(profile / "desk.sqlite"):
        raise RuntimeError("The packaged application failed to initialize its profile.")


def main():
    if tag := os.environ.get("RELEASE_TAG"):
        check_release_tag(tag)
    target = {
        ("win32", "amd64"): "Windows-x64",
        ("darwin", "arm64"): "macOS-arm64",
    }.get((sys.platform, platform.machine().lower()))
    if not target or sys.maxsize <= 2**32:
        raise SystemExit("Use native 64-bit Python on Windows x64 or Apple silicon.")
    output = ROOT / "dist" / f"FiroPaper-{target}.zip"
    if output.exists():
        raise SystemExit(f"Move the existing archive before rebuilding: {output}")
    build = ROOT / "build/ci"
    build.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=build) as tmp:
        work = Path(tmp).resolve()
        collect_notices(work / "notices")
        spec = work / "FiroPaper.spec"
        spec.write_text(SPEC, encoding="utf8")
        subprocess.run(
            [
                sys.executable,
                "-m",
                "PyInstaller",
                "--log-level=WARN",
                "--workpath",
                work / "work",
                "--distpath",
                work / "dist",
                spec,
            ],
            cwd=ROOT,
            check=True,
        )
        archive = work / output.name
        unpacked = work / "unpacked"
        if sys.platform == "darwin":
            # Preserve the app bundle's framework symlinks and executable bits.
            bundle = work / "dist/FiroPaper.app"
            subprocess.run(["ditto", "-c", "-k", "--keepParent", bundle, archive], check=True)
            subprocess.run(["ditto", "-x", "-k", archive, unpacked], check=True)
            executable = unpacked / "FiroPaper.app/Contents/MacOS/FiroPaper"
        else:
            shutil.make_archive(str(archive.with_suffix("")), "zip", work / "dist", "FiroPaper")
            shutil.unpack_archive(archive, unpacked)
            if any(
                p.name.lower() in {"qt6network.dll", "qtuiotouchplugin.dll"}
                for p in unpacked.rglob("*")
            ):
                raise RuntimeError("Unexpected Qt networking libraries in Windows archive.")
            executable = unpacked / "FiroPaper/FiroPaper.exe"
        smoke_test(executable, work / "profile")
        output.parent.mkdir(exist_ok=True)
        archive.rename(output)
    print(f"Packaged and tested {output}")


if __name__ == "__main__":
    main()
