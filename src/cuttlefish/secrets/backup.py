"""An encrypted snapshot of the secrets store under its own passphrase (CUT-328)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from cuttlefish.secrets.store import SecretsStore

_MAGIC = b"CFSB1"
_SALT_BYTES = 16


class BackupError(ValueError):
    """The file is not a backup, or the passphrase is wrong."""


def _fernet(passphrase: str, salt: bytes) -> Fernet:
    key = hashlib.scrypt(
        passphrase.encode("utf-8"), salt=salt, n=2**15, r=8, p=1, maxmem=2**26, dklen=32
    )
    return Fernet(base64.urlsafe_b64encode(key))


def write_backup(store: SecretsStore, path: Path, passphrase: str) -> int:
    """Write every version of every secret to `path` (mode 0600); returns how many."""
    if not passphrase:
        raise BackupError("a backup needs a passphrase")
    rows = store.all_versions()
    salt = os.urandom(_SALT_BYTES)
    token = _fernet(passphrase, salt).encrypt(json.dumps(rows).encode("utf-8"))
    path.write_bytes(b"")
    path.chmod(0o600)
    path.write_bytes(_MAGIC + salt + token)
    return len(rows)


def restore_backup(store: SecretsStore, path: Path, passphrase: str) -> int:
    """Read `path` into an empty store; a wrong passphrase or damaged file changes nothing."""
    raw = path.read_bytes()
    if not raw.startswith(_MAGIC) or len(raw) < len(_MAGIC) + _SALT_BYTES:
        raise BackupError("this is not a cuttlefish secrets backup")
    salt = raw[len(_MAGIC) : len(_MAGIC) + _SALT_BYTES]
    try:
        plain = _fernet(passphrase, salt).decrypt(raw[len(_MAGIC) + _SALT_BYTES :])
    except InvalidToken as exc:
        raise BackupError("wrong passphrase, or the backup is damaged") from exc
    rows = [(a, b, c, int(d), e) for a, b, c, d, e in json.loads(plain)]
    store.restore_versions(rows)
    return len(rows)
