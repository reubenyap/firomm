"""Local, passphrase-encrypted storage. No exchange or engine dependencies."""

import errno
import json
import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from unicodedata import normalize

from cryptography.exceptions import InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

from .model import TRADING_VENUES, VENUES
from .venues import local_path

# Both authenticated formats fix the same algorithms and KDF parameters.
# Only version 2 normalizes passphrases. Version 1 always uses exact UTF-8.
_V1 = b"FIROMM-VAULT\x01"
MAGIC = b"FIROMM-VAULT\x02"
SALT_SIZE = 16
NONCE_SIZE = 12
MAX_FILE = 64 * 1024
MIN_PHRASE = 15
_WRITES = Lock()


class VaultError(Exception):
    """Safe to display. Never include supplied values in messages."""


def trading_slot(venue: str) -> str:
    if venue not in TRADING_VENUES:
        raise VaultError("Choose a supported venue for real trading.")
    return f"{venue} trading"


# Existing vault names remain reserved for the original, non-trading entries.
TRADING_SLOTS = tuple(trading_slot(venue) for venue in TRADING_VENUES)
SLOTS = VENUES + TRADING_SLOTS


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


def _check_trading_keys(entries):
    for venue in TRADING_VENUES:
        trading = entries.get(trading_slot(venue))
        if trading is None:
            continue
        if not trading.secret:
            raise VaultError("Enter the paired API secret for real trading.")
        if venue in entries and entries[venue].key == trading.key:
            raise VaultError("Use separate API keys for Read account and Real trading.")


def _cipher(phrase: str, salt: bytes) -> AESGCM:
    try:
        # RFC 9106, second recommended Argon2id profile. Memory is in KiB.
        kdf = Argon2id(salt=salt, length=32, iterations=3, lanes=4, memory_cost=65536)
        return AESGCM(kdf.derive(phrase.encode("utf-8")))
    except (UnsupportedAlgorithm, MemoryError, ValueError):
        raise VaultError("Encryption is unavailable. No keys were saved.") from None


def _link_or_create(staged, path, ciphertext):
    try:
        os.link(staged, path)
        return
    except OSError as exc:
        if exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM):
            raise
    # Some local volumes cannot publish a hard link. Keep exclusive creation,
    # though an abrupt shutdown here may leave an incomplete first vault.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    created = None
    try:
        with os.fdopen(fd, "wb") as file:
            created = os.fstat(fd)
            file.write(ciphertext)
            file.flush()
            os.fsync(fd)
    except OSError:
        with suppress(FileNotFoundError):
            if created is not None and os.path.samestat(created, path.lstat()):
                path.unlink()
        raise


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
        if len(content) > MAX_FILE or not content.startswith((_V1, MAGIC)):
            raise VaultError("Unrecognized or damaged vault. Keep the original file.")
        return content

    def exists(self):
        return self._read() is not None

    def unlock(self, phrase: str, *, create: bool = False):
        self.lock()
        data = self._read()
        if create or (data and data.startswith(MAGIC)):
            phrase = normalize("NFC", phrase)
        if len(phrase) > 1024 or len(phrase.strip()) < MIN_PHRASE:
            raise VaultError(f"Use a unique vault passphrase of {MIN_PHRASE} to 1,024 characters.")
        if create and len(set(phrase.strip())) == 1:
            raise VaultError("Choose a passphrase with more than one distinct character.")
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
                if not isinstance(raw, dict) or not raw.keys() <= set(SLOTS):
                    raise ValueError
                entries = {}
                for venue, fields in raw.items():
                    if not isinstance(fields, list) or len(fields) != 2:
                        raise ValueError
                    entries[venue] = Entry(*fields)
                _check_trading_keys(entries)
            except (InvalidTag, ValueError, TypeError, VaultError, RecursionError):
                raise VaultError("Wrong passphrase or damaged vault. Nothing was changed.") from None
        self._cipher = cipher
        self._header = header
        self._entries = entries
        self._saved = data

    def get(self, venue: str) -> Entry | None:
        if not self.unlocked or venue not in SLOTS:
            raise VaultError("Unlock the vault and choose a supported venue.")
        return self._entries.get(venue)

    def validate_entry(self, venue: str, entry: Entry):
        self.get(venue)
        if not isinstance(entry, Entry):
            raise VaultError("Invalid API fields.")
        _check_trading_keys({**self._entries, venue: entry})

    def save(self, venue: str, entry: Entry):
        with _WRITES:
            self.validate_entry(venue, entry)
            self._commit({**self._entries, venue: entry})

    def remove(self, venue: str):
        with _WRITES:
            if self.get(venue) is None:
                raise VaultError("No saved entry for this venue.")
            self._commit({v: item for v, item in self._entries.items() if v != venue})

    def _check_current(self):
        # The desk holds the profile writer lock. Check for a backup restore
        # both before staging and immediately before publication.
        try:
            current = self._read()
        except (OSError, VaultError, ValueError):
            self.lock()
            raise
        if current != self._saved:
            self.lock()
            raise VaultError("Vault changed on disk. Unlock it again.")

    def _commit(self, entries):
        self._check_current()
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
            self._check_current()
            if self._saved is not None:
                os.replace(staged, self.path)
            else:
                # Publish a new vault only if the destination is still absent.
                # Windows rename fails if it exists. POSIX rename overwrites.
                try:
                    if os.name == "nt":
                        os.rename(staged, self.path)
                    else:
                        _link_or_create(staged, self.path, data)
                except FileExistsError:
                    self.lock()
                    raise VaultError("Vault changed on disk. Unlock it again.") from None
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)
        self._saved = data
        self._entries = entries
