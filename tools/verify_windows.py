"""Compare the tested ZIP with the signing result in a read-only CI job."""

import hashlib
import stat
import sys
from pathlib import PurePosixPath
from zipfile import ZipFile

EXE = "FiroMM/FiroMM.exe"


def manifest(path):
    entries = {}
    names = set()
    with ZipFile(path) as archive:
        for entry in archive.infolist():
            name = entry.filename
            parts = PurePosixPath(name)
            mode = stat.S_IFMT(entry.external_attr >> 16)
            if (
                not parts.is_relative_to("FiroMM")
                or ".." in parts.parts
                or "\\" in name
                or ":" in name
                or name != str(parts) + ("/" if entry.is_dir() else "")
                or name != entry.orig_filename
                or name.rstrip("/").casefold() in names
                or mode not in (0, stat.S_IFDIR if entry.is_dir() else stat.S_IFREG)
            ):
                raise ValueError(f"Unexpected or duplicate ZIP entry: {name!r}")
            names.add(name.rstrip("/").casefold())
            with archive.open(entry) as file:
                entries[name] = hashlib.file_digest(file, "sha256").digest()
    if EXE not in entries:
        raise ValueError("Missing FiroMM.exe")
    return entries


def compare(unsigned, signed):
    original, result = manifest(unsigned), manifest(signed)
    if original.pop(EXE) == result.pop(EXE):
        raise ValueError("Signing left FiroMM.exe unchanged")
    if original != result:
        raise ValueError("Signing changed files outside FiroMM.exe")


if __name__ == "__main__":
    compare(*sys.argv[1:])
