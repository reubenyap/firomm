"""Exercise the production KDF with fresh, disposable values only."""

import errno
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from firomm.model import VENUES
from firomm.vault import (
    MAGIC,
    MAX_FILE,
    NONCE_SIZE,
    SALT_SIZE,
    Entry,
    Vault,
    VaultError,
    _cipher,
    _link_or_create,
)


def sample():
    return os.urandom(24).hex()


class VaultTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.vault = Vault(self.profile)
        self.path = self.vault.path
        self.phrase = sample()
        self.entry = Entry(sample(), sample())
        self.venue = VENUES[0]

    def assert_redacted(self, data):
        for text in (self.phrase, self.entry.key, self.entry.secret, self.venue):
            self.assertFalse(text.encode() in data, "Sensitive text found outside the vault")

    def create(self):
        self.vault.unlock(self.phrase, create=True)
        self.assertFalse(self.path.exists())
        self.vault.save(self.venue, self.entry)
        return self.path.read_bytes()

    def test_encrypted_lifecycle(self):
        initial = self.create()
        self.assertTrue(initial.startswith(MAGIC))
        self.assert_redacted(initial)
        self.assert_redacted(repr(self.entry).encode())
        if os.name == "posix":
            self.assertEqual(self.path.stat().st_mode & 0o077, 0)
        self.vault.save(self.venue, self.entry)
        offset = len(MAGIC) + SALT_SIZE
        self.assertNotEqual(
            initial[offset : offset + NONCE_SIZE],
            self.path.read_bytes()[offset : offset + NONCE_SIZE],
        )
        other = Entry(sample())
        self.vault.save(VENUES[1], other)
        self.vault.lock()
        with self.assertRaises(VaultError):
            self.vault.get(self.venue)
        reopened = Vault(self.profile)
        reopened.unlock(self.phrase)
        self.assertEqual(reopened.get(self.venue), self.entry)
        self.assertEqual(reopened.get(VENUES[1]), other)
        self.assertIsNone(reopened.get(VENUES[2]))
        reopened.save(self.venue, other)
        reopened.remove(VENUES[1])
        reopened.unlock(self.phrase)
        self.assertIsNone(reopened.get(VENUES[1]))
        self.assertEqual(reopened.get(self.venue), other)
        reopened.remove(self.venue)
        self.assertFalse(reopened.unlocked)
        self.assertFalse(self.path.exists())
        self.assertNotEqual(initial[:offset], self.create()[:offset])

    def test_wrong_passphrase_and_tampering_fail_closed(self):
        original = self.create()
        with self.assertRaises(VaultError) as raised:
            self.vault.unlock(sample())
        self.assert_redacted(str(raised.exception).encode())
        self.assertFalse(self.vault.unlocked)
        self.assertEqual(original, self.path.read_bytes())
        for i in (0, len(MAGIC), len(MAGIC) + SALT_SIZE, -1):
            damaged = bytearray(original)
            damaged[i] ^= 1
            self.assert_rejected(damaged)
        for invalid in (original[:20], b"", MAGIC + bytes(MAX_FILE), b"{}"):
            self.assert_rejected(invalid)

    def assert_rejected(self, data):
        self.path.write_bytes(data)
        for create in (True, False):
            with self.assertRaises(VaultError):
                self.vault.unlock(self.phrase, create=create)
            self.assertFalse(self.vault.unlocked)
            self.assertEqual(self.path.read_bytes(), data)

    def test_invalid_entries_do_not_create_plaintext_files(self):
        for phrase in (self.phrase[:14], " " * 16, self.phrase * 25, "x" * 15, "e\u0301" * 15):
            with self.assertRaises(VaultError):
                self.vault.unlock(phrase, create=True)
        self.vault.unlock(self.phrase, create=True)
        for invalid in ("", " ", sample() + "\n", sample() * 50):
            with self.assertRaises(VaultError):
                Entry(invalid)
        with self.assertRaises(VaultError):
            self.vault.save("Unknown", self.entry)
        self.assertEqual(list(self.profile.iterdir()), [])

    def test_new_vault_uses_canonically_equivalent_passphrases(self):
        self.phrase += "e\u0301"
        self.create()
        self.vault.unlock(self.phrase[:-2] + "\u00e9")
        self.assertEqual(self.vault.get(self.venue), self.entry)

    def test_v1_passphrases_keep_exact_bytes_even_after_editing(self):
        for phrase in ("x" * 15, self.phrase + "e\u0301"):
            salt, nonce = os.urandom(SALT_SIZE), os.urandom(NONCE_SIZE)
            header = b"FIROMM-VAULT\x01" + salt
            payload = json.dumps({self.venue: [self.entry.key, self.entry.secret]}).encode()
            self.path.write_bytes(
                header + nonce + _cipher(phrase, salt).encrypt(nonce, payload, header)
            )
            self.vault.unlock(phrase)
            self.vault.save(VENUES[1], self.entry)
            self.assertTrue(self.path.read_bytes().startswith(header))
            self.vault.unlock(phrase)
            self.assertEqual(self.vault.get(VENUES[1]), self.entry)
        with self.assertRaises(VaultError):
            self.vault.unlock(self.phrase + "\u00e9")

    def test_atomic_write_failure_preserves_old_vault(self):
        original = self.create()

        def fail(staged, destination):
            self.assertEqual(staged.parent, self.profile)
            self.assertEqual(destination, self.path)
            self.assert_redacted(staged.read_bytes())
            raise OSError("Simulated write failure")

        with patch("firomm.vault.os.replace", side_effect=fail), self.assertRaises(OSError):
            self.vault.save(VENUES[1], self.entry)
        self.assertEqual(list(self.profile.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), original)
        self.assertIsNone(self.vault.get(VENUES[1]))
        self.vault.unlock(self.phrase)
        self.assertEqual(self.vault.get(self.venue), self.entry)

    def test_replaced_vault_never_overwritten_or_removed(self):
        self.create()
        stale = Vault(self.profile)
        stale.unlock(self.phrase)
        self.vault.save(self.venue, Entry(sample()))
        updated = self.path.read_bytes()
        with self.assertRaises(VaultError):
            stale.remove(self.venue)
        self.assertFalse(stale.unlocked)
        self.assertEqual(self.path.read_bytes(), updated)
        with self.assertRaises(VaultError):
            stale.unlock(self.phrase, create=True)

    def test_restore_during_staging_is_preserved(self):
        original = self.create()
        self.vault.save(VENUES[1], self.entry)
        with (
            patch("firomm.vault.os.fsync", side_effect=lambda _: self.path.write_bytes(original)),
            self.assertRaisesRegex(VaultError, "changed"),
        ):
            self.vault.save(VENUES[2], self.entry)
        self.assertFalse(self.vault.unlocked)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.profile.iterdir()), [self.path])

    def test_competing_updates_cannot_both_replace_the_same_revision(self):
        self.create()
        second = Vault(self.profile)
        second.unlock(self.phrase)
        ready = Barrier(2)

        def update(vault, venue):
            ready.wait(timeout=5)
            try:
                vault.save(venue, self.entry)
            except VaultError:
                self.assertFalse(vault.unlocked)
                return False
            return True

        with ThreadPoolExecutor(2) as pool:
            saved = list(pool.map(update, (self.vault, second), VENUES[1:]))
        self.assertEqual(sum(saved), 1)
        self.vault.unlock(self.phrase)
        self.assertEqual([bool(self.vault.get(v)) for v in VENUES[1:]], saved)

    def test_initial_publication_never_clobbers_a_concurrent_create(self):
        restored = self.create()
        self.path.unlink()
        self.vault.unlock(sample(), create=True)
        publish = os.rename if os.name == "nt" else os.link

        def race(staged, destination):
            destination.write_bytes(restored)
            publish(staged, destination)

        with (
            patch.object(os, publish.__name__, side_effect=race),
            self.assertRaisesRegex(VaultError, "changed"),
        ):
            self.vault.save(self.venue, self.entry)
        self.assertFalse(self.vault.unlocked)
        self.assertEqual(self.path.read_bytes(), restored)
        self.assertEqual(list(self.profile.iterdir()), [self.path])

    def test_first_save_keeps_published_state_when_staging_cleanup_fails(self):
        self.vault.unlock(self.phrase, create=True)
        posix = SimpleNamespace(**{**vars(os), "name": "posix"})
        with (
            patch("firomm.vault.os", posix),
            patch.object(Path, "unlink", side_effect=PermissionError("cleanup failed")),
        ):
            warning = self.vault.save(self.venue, self.entry)
        self.assertIn("encrypted temporary file", warning)
        self.assertEqual(self.vault.get(self.venue), self.entry)
        [staged] = self.profile.glob(".firomm-vault-*.tmp")
        self.assertEqual(staged.read_bytes(), self.path.read_bytes())
        self.assert_redacted(staged.read_bytes())
        reopened = Vault(self.profile)
        reopened.unlock(self.phrase)
        self.assertEqual(reopened.get(self.venue), self.entry)
        self.vault.save(VENUES[1], self.entry)
        reopened.unlock(self.phrase)
        self.assertEqual(reopened.get(VENUES[1]), self.entry)

    def test_linkless_first_save_is_exclusive_and_only_writes_ciphertext(self):
        data = self.create()
        staged = self.path.rename(self.profile / "staged")
        for code in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM}:
            with (
                self.subTest(code=code),
                patch.object(os, "link", side_effect=OSError(code, "no links")),
            ):
                _link_or_create(staged, self.path, data)
                if os.name == "posix":
                    self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
                with self.assertRaises(FileExistsError):
                    _link_or_create(staged, self.path, b"other")
                self.assertEqual(self.path.read_bytes(), data)
                self.assert_redacted(data)
                self.vault.unlock(self.phrase)
                self.assertEqual(self.vault.get(self.venue), self.entry)
                self.path.unlink()
        with (
            patch.object(os, "link", side_effect=OSError(errno.EIO, "disk")),
            self.assertRaises(OSError),
        ):
            _link_or_create(staged, self.path, data)
        self.assertFalse(self.path.exists())

    def test_failed_linkless_save_removes_only_its_own_file(self):
        data = self.create()
        staged = self.path.rename(self.profile / "staged")
        self.enterContext(patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, "no links")))
        self.enterContext(patch.object(os, "fsync", side_effect=OSError("disk full")))
        with self.assertRaises(OSError):
            _link_or_create(staged, self.path, data)
        self.assertFalse(self.path.exists())

        lstat = Path.lstat

        def restore_before_cleanup(path):
            staged.replace(path)
            return lstat(path)

        with patch.object(Path, "lstat", restore_before_cleanup), self.assertRaises(OSError):
            _link_or_create(staged, self.path, data)
        self.assertEqual(self.path.read_bytes(), data)

    def test_encryption_unavailable_has_no_plaintext_fallback(self):
        with patch("firomm.vault.Argon2id", side_effect=MemoryError), self.assertRaises(VaultError):
            self.vault.unlock(self.phrase, create=True)
        self.assertFalse(self.vault.unlocked)
        self.assertFalse(self.path.exists())

    def test_damaged_replacement_locks_open_vault(self):
        self.create()
        self.path.write_bytes(b"damaged")
        with self.assertRaises(VaultError):
            self.vault.save(self.venue, self.entry)
        self.assertFalse(self.vault.unlocked)
        self.assertEqual(self.path.read_bytes(), b"damaged")
