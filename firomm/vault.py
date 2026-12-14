"""Local, passphrase-encrypted storage. No exchange or engine dependencies."""

import json
import os
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from cryptography.exceptions import InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

from .model import VENUES
from .venues import local_path

# The version fixes the algorithms and KDF parameters. A file cannot select
# arbitrary memory costs or weaker parameters.
MAGIC = b"FIROMM-VAULT\x01"
SALT_SIZE = 16
NONCE_SIZE = 12
MAX_FILE = 64 * 1024
MIN_PHRASE = 15


class VaultError(Exception):
    """Safe to display. Never include supplied values in messages."""


@dataclass(frozen=True, repr=False)
class Entry:
    key: str
    secret: str = ""

    def __post_init__(self):
        for value in (self.key, self.secret):
            if not isinstance(value, str) or len(value) > 2048 or (value and not value.isprintable()):
                raise VaultError("Use single-line values of at most 2,048 characters.")
            if value.strip() != value:
                raise VaultError("Remove leading and trailing spaces from the API fields.")
        if not self.key:
            raise VaultError("Enter an API key.")


def _cipher(phrase: str, salt: bytes) -> AESGCM:
    try:
        # RFC 9106, second recommended Argon2id profile. Memory is in KiB.
        kdf = Argon2id(salt=salt, length=32, iterations=3, lanes=4, memory_cost=65536)
        return AESGCM(kdf.derive(phrase.encode("utf-8")))
    except (UnsupportedAlgorithm, MemoryError, ValueError):
        raise VaultError("Encryption is unavailable. No keys were saved.") from None


class Vault:
    """One short-lived, UI-only session. Only authenticated ciphertext reaches disk."""

    def __init__(self, profile: Path):
        self.path = profile / "keys.firovault"
        self.lock()

    def lock(self):
        self._cipher = None
        self._entries = {}
        self._header = b""
        self._saved = None

    @property
    def unlocked(self):
        return self._cipher is not None

    def _read(self):
        path = local_path(self.path)
        try:
            with path.open("rb") as file:
                content = file.read(MAX_FILE + 1)
        except FileNotFoundError:
            return None
        if len(content) > MAX_FILE or not content.startswith(MAGIC):
            raise VaultError("Unrecognized or damaged vault. Keep the original file.")
        return content

    def exists(self):
        return self._read() is not None

    def unlock(self, phrase: str, *, create: bool = False):
        self.lock()
        data = self._read()
        if len(phrase) > 1024 or len(phrase.strip()) < MIN_PHRASE:
            raise VaultError(f"Use a unique vault passphrase of {MIN_PHRASE} to 1,024 characters.")
        if create != (data is None):
            raise VaultError("Vault changed. Close this window and reopen it.")
        start = len(MAGIC) + SALT_SIZE
        if create:
            header = MAGIC + os.urandom(SALT_SIZE)
            cipher = _cipher(phrase, header[len(MAGIC) :])
            entries = {}
        else:
            if len(data) < start + NONCE_SIZE + 16:
                raise VaultError("Truncated vault. Restore an intact copy.")
            header = data[:start]
            cipher = _cipher(phrase, header[len(MAGIC) :])
            try:
                payload = cipher.decrypt(
                    data[start : start + NONCE_SIZE], data[start + NONCE_SIZE :], header
                )
                raw = json.loads(payload)
                if not isinstance(raw, dict) or not raw.keys() <= set(VENUES):
                    raise ValueError
                entries = {}
                for venue, fields in raw.items():
                    if not isinstance(fields, list) or len(fields) != 2:
                        raise ValueError
                    entries[venue] = Entry(*fields)
            except (InvalidTag, ValueError, TypeError, VaultError, RecursionError):
                raise VaultError("Wrong passphrase or damaged vault. Nothing was changed.") from None
        self._cipher = cipher
        self._header = header
        self._entries = entries
        self._saved = data

    def get(self, venue: str) -> Entry | None:
        if not self.unlocked or venue not in VENUES:
            raise VaultError("Unlock the vault and choose a supported venue.")
        return self._entries.get(venue)

    def save(self, venue: str, entry: Entry):
        self.get(venue)
        if not isinstance(entry, Entry):
            raise VaultError("Invalid API fields.")
        self._commit({**self._entries, venue: entry})

    def remove(self, venue: str):
        if self.get(venue) is None:
            raise VaultError("No saved entry for this venue.")
        self._commit({v: item for v, item in self._entries.items() if v != venue})

    def _commit(self, entries):
        # The worker holds the profile lock. Also detect a restore or manual
        # replacement while this dialog was open.
        try:
            current = self._read()
        except (OSError, VaultError, ValueError):
            self.lock()
            raise
        if current != self._saved:
            self.lock()
            raise VaultError("Vault changed on disk. Unlock it again.")
        if not entries:
            self.path.unlink()
            self.lock()
            return
        payload = json.dumps(
            {v: [item.key, item.secret] for v, item in entries.items()},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        nonce = os.urandom(NONCE_SIZE)
        data = self._header + nonce + self._cipher.encrypt(nonce, payload, self._header)
        if len(data) > MAX_FILE:
            raise VaultError("Vault too large. Shorten the values.")
        # mkstemp-style creation is exclusive and owner-only on POSIX.
        # Always stage ciphertext on the same volume for atomic replacement.
        staged = None
        try:
            with NamedTemporaryFile(
                dir=self.path.parent, prefix=".firomm-vault-", suffix=".tmp", delete=False
            ) as temp:
                staged = Path(temp.name)
                temp.write(data)
                temp.flush()
                os.fsync(temp.fileno())
            os.replace(staged, self.path)
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)
        self._saved = data
        self._entries = entries
