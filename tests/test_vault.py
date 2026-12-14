"""Exercise the production KDF with fresh, disposable values only."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from firomm.model import VENUES
from firomm.vault import MAGIC, MAX_FILE, NONCE_SIZE, SALT_SIZE, Entry, Vault, VaultError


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
        for phrase in (self.phrase[:14], " " * 16, self.phrase * 25):
            with self.assertRaises(VaultError):
                self.vault.unlock(phrase, create=True)
        self.vault.unlock(self.phrase, create=True)
        for invalid in ("", " ", sample() + "\n", sample() * 50):
            with self.assertRaises(VaultError):
                Entry(invalid)
        with self.assertRaises(VaultError):
            self.vault.save("Unknown", self.entry)
        self.assertEqual(list(self.profile.iterdir()), [])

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
