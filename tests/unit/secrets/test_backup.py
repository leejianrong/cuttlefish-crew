"""Unit: encrypted secrets backup and restore (CUT-328)."""

from __future__ import annotations

from pathlib import Path

import pytest

from cuttlefish.secrets.backup import BackupError, restore_backup, write_backup
from cuttlefish.secrets.store import SecretsStore, generate_key


def _store(path: Path) -> SecretsStore:
    return SecretsStore.open(path, key=generate_key())


def test_a_restore_on_a_fresh_store_reproduces_every_version(tmp_path: Path) -> None:
    source = _store(tmp_path / "a.db")
    source.set("p", "TOKEN", "one")
    source.set("p", "TOKEN", "two")
    source.set("p", "DB", "prod-db", "prod")
    backup = tmp_path / "b.cfsb"
    assert write_backup(source, backup, "correct horse") == 3
    target = _store(tmp_path / "c.db")  # a different store key: the backup does not need ours
    assert restore_backup(target, backup, "correct horse") == 3
    assert target.get("p", "TOKEN") == "two"
    assert target.get_version("p", "TOKEN", 1) == "one"
    assert target.get("p", "DB", "prod") == "prod-db"


def test_the_backup_file_holds_no_plaintext_and_is_owner_only(tmp_path: Path) -> None:
    source = _store(tmp_path / "a.db")
    source.set("p", "TOKEN", "super-secret-value")
    backup = tmp_path / "b.cfsb"
    write_backup(source, backup, "pw")
    assert b"super-secret-value" not in backup.read_bytes()
    assert backup.stat().st_mode & 0o777 == 0o600


def test_a_wrong_passphrase_or_a_damaged_file_writes_nothing(tmp_path: Path) -> None:
    source = _store(tmp_path / "a.db")
    source.set("p", "TOKEN", "v")
    backup = tmp_path / "b.cfsb"
    write_backup(source, backup, "right")
    target = _store(tmp_path / "c.db")
    with pytest.raises(BackupError):
        restore_backup(target, backup, "wrong")
    (tmp_path / "junk").write_bytes(b"not a backup")
    with pytest.raises(BackupError):
        restore_backup(target, tmp_path / "junk", "right")
    assert target.list_names("p") == []


def test_a_restore_into_a_store_that_has_secrets_is_refused(tmp_path: Path) -> None:
    source = _store(tmp_path / "a.db")
    source.set("p", "TOKEN", "v")
    backup = tmp_path / "b.cfsb"
    write_backup(source, backup, "pw")
    with pytest.raises(ValueError, match="empty"):
        restore_backup(source, backup, "pw")
