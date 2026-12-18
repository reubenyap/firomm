"""Signing may only change the packaged Windows executable."""

import unittest
from io import BytesIO
from zipfile import ZipFile, ZipInfo

from tools.verify_windows import EXE, compare

DLL = "FiroMM/_internal/example.dll"


def archive(*entries):
    buf = BytesIO()
    with ZipFile(buf, "w") as z:
        for name, data in entries:
            z.writestr(name, data)
    buf.seek(0)
    return buf


class SigningTests(unittest.TestCase):
    def setUp(self):
        self.original = archive((EXE, b"unsigned"), (DLL, b"library"))

    def test_reordering_allowed(self):
        compare(self.original, archive((DLL, b"library"), (EXE, b"signed")))

    def test_payload_changes_block_release(self):
        signed = (EXE, b"signed")
        dll = (DLL, b"library")
        link = ZipInfo(DLL)
        link.external_attr = 0o120777 << 16
        for entries in (
            (dll,),
            (signed,),
            (signed, (DLL, b"changed")),
            (signed, (link, b"library")),
            (signed, dll, ("FiroMM/extra", b"new")),
            (signed, dll, (EXE.lower(), b"other")),
            (signed, dll, ("FiroMM/../other", b"other")),
            ((EXE, b"unsigned"), dll),
        ):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                compare(self.original, archive(*entries))

    def test_duplicate_names_block_release(self):
        with self.assertWarns(UserWarning):
            duplicate = archive((EXE, b"first"), (EXE, b"signed"), (DLL, b"library"))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            compare(self.original, duplicate)
