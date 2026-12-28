"""Build a native desktop ZIP and launch a fresh extraction before publishing it."""

import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tomllib
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]

# The spec lives in an isolated build directory. PyInstaller runs from the repository root.
SPEC = """
import sys
from pathlib import Path

src = Path.cwd() / "firomm"
resource = None
a = Analysis(
    [str(src / "__main__.py")],
    datas=[(str(Path.cwd() / "LICENSE"), "."),
           (str(src / "presets.v1.json"), "firomm"),
           (str(src / "*.svg"), "firomm"),
           (str(src / "fixtures/spot.v1.json"), "firomm/fixtures")],
    excludes=["PySide6.QtNetwork"],
)
if sys.platform == "win32":
    from PyInstaller.utils.win32 import versioninfo as vi

    # The unused TUIO touch plugin pulls in a native network DLL.
    skip = ("qtuiotouchplugin.dll", "qt6network.dll")
    a.binaries = [row for row in a.binaries if not row[0].lower().endswith(skip)]

    # Embed the product name and version for the post-extraction metadata check.
    parts = tuple(map(int, version.split(".")))
    if len(parts) != 3 or not all(0 <= part <= 65535 for part in parts):
        raise ValueError("Windows builds require three 16-bit version components.")
    fixed = (*parts, 0)
    strings = vi.StringTable("040904B0", [
        vi.StringStruct("ProductName", "Firo Market Maker"),
        vi.StringStruct("ProductVersion", version),
        vi.StringStruct("FileDescription", "Firo Market Maker"),
        vi.StringStruct("FileVersion", version),
        vi.StringStruct("OriginalFilename", "FiroMM.exe"),
    ])
    resource = vi.VSVersionInfo(
        vi.FixedFileInfo(filevers=fixed, prodvers=fixed),
        [vi.StringFileInfo([strings]), vi.VarFileInfo([vi.VarStruct("Translation", [1033, 1200])])],
    )
exe = EXE(PYZ(a.pure), a.scripts, name="FiroMM", console=False, exclude_binaries=True, version=resource)
app = COLLECT(exe, a.binaries, a.datas, name="FiroMM")
if sys.platform == "darwin":
    BUNDLE(app, name="FiroMM.app", version=version, bundle_identifier="com.github.reubenyap.firomm",
           info_plist={"CFBundleName": "FiroMM", "CFBundleDisplayName": "Firo Market Maker"})
"""


def release_version():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf8"))["project"]["version"]
    if os.getenv("GITHUB_REF_TYPE") == "tag" and os.getenv("GITHUB_REF_NAME") != f"v{version}":
        raise SystemExit(f"Release tag must match pyproject.toml. Expected v{version}.")
    return version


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


def check_windows_metadata(executable, version):
    from PyInstaller.utils.win32 import versioninfo

    resource = versioninfo.read_version_info_from_executable(str(executable))
    expected = {
        "ProductName": "Firo Market Maker",
        "ProductVersion": version,
        "FileVersion": version,
        "OriginalFilename": "FiroMM.exe",
    }
    tables = [
        table
        for info in resource.kids
        if isinstance(info, versioninfo.StringFileInfo)
        for table in info.kids
    ]
    if len(tables) != 1 or not expected.items() <= {(s.name, s.val) for s in tables[0].kids}:
        raise ValueError("The packaged executable does not match the Windows release metadata.")


def main():
    version = release_version()
    target = {
        ("win32", "amd64"): "Windows-x64",
        ("darwin", "arm64"): "macOS-arm64",
    }.get((sys.platform, platform.machine().lower()))
    if not target or sys.maxsize <= 2**32:
        raise SystemExit("Use native 64-bit Python on Windows x64 or Apple silicon.")
    output = ROOT / "dist" / f"FiroMM-{target}.zip"
    if output.exists():
        raise SystemExit(f"Move the existing archive before rebuilding: {output}")
    build = ROOT / "build/ci"
    build.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=build) as tmp:
        work = Path(tmp).resolve()
        spec = work / "FiroMM.spec"
        spec.write_text(f"version = {version!r}\n" + SPEC, encoding="utf8")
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
            bundle = work / "dist/FiroMM.app"
            subprocess.run(["ditto", "-c", "-k", "--keepParent", bundle, archive], check=True)
            subprocess.run(["ditto", "-x", "-k", archive, unpacked], check=True)
            executable = unpacked / "FiroMM.app/Contents/MacOS/FiroMM"
        else:
            shutil.make_archive(str(archive.with_suffix("")), "zip", work / "dist", "FiroMM")
            shutil.unpack_archive(archive, unpacked)
            if any(
                p.name.lower() in {"qt6network.dll", "qtuiotouchplugin.dll"}
                for p in unpacked.rglob("*")
            ):
                raise RuntimeError("Unexpected Qt networking libraries in Windows archive.")
            executable = unpacked / "FiroMM/FiroMM.exe"
            check_windows_metadata(executable, version)
        smoke_test(executable, work / "profile")
        output.parent.mkdir(exist_ok=True)
        archive.rename(output)
    print(f"Packaged and tested {output}")


if __name__ == "__main__":
    main()
