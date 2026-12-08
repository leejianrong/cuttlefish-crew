"""An encrypted-at-rest, project-scoped secrets store (ADR-0006).

``.cuttlefish/secrets.db`` — its own SQLite file, never a table inside
``episodic.db`` or satay's own ``.satay/`` store, the same discipline
ADR-0004 already holds for episodic memory (docs/QUESTIONS.md Q7), extended
here rather than special-cased for a second kind of durable state.

Every value is encrypted with Fernet (symmetric, authenticated) under
``CUTTLEFISH_SECRETS_KEY`` — a key the operator generates once
(:func:`generate_key`) and holds themselves; this store never derives it from,
or makes it depend on, any secret it itself protects. A row's ``scope`` is
either a project's own name or :data:`SHARED_SCOPE`; :meth:`SecretsStore.resolve`
is the only lookup that ever crosses that boundary (a project's own value wins,
falling back to the shared one), so a caller never has to reimplement that
precedence itself.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from cryptography.fernet import Fernet

#: The scope every project can read from in addition to its own (Q34: "the
#: option of secrets shared across projects, like a personal OpenRouter key").
SHARED_SCOPE = "*"

#: What a task belongs to when the operator names no project of its own
#: (`cuttlefish.cli`'s `--project`, defaulting to `--root`'s own directory
#: name in practice) -- there is no formal `Project` entity yet (slice D's
#: job, docs/SLICES.md); this is a plain string bucket, nothing more
#: (docs/QUESTIONS.md Q38).
DEFAULT_PROJECT = "default"

SECRETS_KEY_ENV = "CUTTLEFISH_SECRETS_KEY"

#: The environment every secret belongs to unless one is named (ADR-0058).
DEFAULT_ENVIRONMENT = "default"
_ENVIRONMENT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")

#: A secret becomes an environment variable, so its name is one: capitals, digits and underscores.
_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")
MAX_NAME_CHARS = 128
MAX_VALUE_CHARS = 16_384


def default_secrets_db() -> Path:
    """``~/.cuttlefish/secrets.db``: the dashboard's store, beside ``projects.db``. One file for
    every project, so a shared secret really is shared (a project root's own
    ``.cuttlefish/secrets.db``, which ``cuttlefish secrets`` writes, only ever sees that folder)."""
    return Path.home() / ".cuttlefish" / "secrets.db"


def check_name(name: str) -> None:
    """Raise ``ValueError`` saying what is wrong with a secret's name, or return."""
    if not name or len(name) > MAX_NAME_CHARS or _NAME.fullmatch(name) is None:
        raise ValueError(
            "a secret's name uses capital letters, digits and underscores, starting with a "
            "letter or underscore, like GITHUB_TOKEN"
        )


def check_environment(environment: str) -> None:
    """Raise ``ValueError`` when an environment name is not lowercase letters, digits, - or _."""
    if _ENVIRONMENT.fullmatch(environment) is None:
        raise ValueError(
            "an environment's name is lowercase letters, digits, - and _, at most 32 characters, "
            "like prod"
        )


def check_value(value: str) -> None:
    """Raise ``ValueError`` when a secret's value is empty or too long, or return."""
    if not value:
        raise ValueError("a secret needs a value")
    if len(value) > MAX_VALUE_CHARS:
        raise ValueError(f"a secret's value is at most {MAX_VALUE_CHARS} characters")


class SecretsResolver(Protocol):
    """What a delegation needs of a secrets store: look names up, and close."""

    def resolve(
        self, project: str, names: Sequence[str], environment: str = DEFAULT_ENVIRONMENT
    ) -> dict[str, str]: ...

    def close(self) -> None: ...


_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS secret_versions (
    scope TEXT NOT NULL,
    environment TEXT NOT NULL,
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    ciphertext BLOB NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (scope, environment, name, version)
)
"""

_CREATE_AUDIT = """
CREATE TABLE IF NOT EXISTS secret_audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    event TEXT NOT NULL,
    scope TEXT NOT NULL,
    environment TEXT NOT NULL,
    name TEXT NOT NULL,
    actor TEXT NOT NULL,
    prev TEXT NOT NULL,
    hash TEXT NOT NULL
)
"""

_LEGACY_TABLE = "secrets"

#: Who an audited action is attributed to when the caller names no one (the local CLI).
LOCAL_ACTOR = "local"


class MissingSecretsKeyError(RuntimeError):
    """`CUTTLEFISH_SECRETS_KEY` isn't set (checked before the store is opened,
    not mid-task -- the same fail-closed posture Q17 already established for a
    missing binary)."""


class InvalidSecretsKeyError(RuntimeError):
    """`CUTTLEFISH_SECRETS_KEY` is set but isn't a valid Fernet key."""


def generate_key() -> str:
    """A fresh `CUTTLEFISH_SECRETS_KEY` value (`cuttlefish secrets generate-key`)."""
    return Fernet.generate_key().decode("ascii")


class SecretsStore:
    """An encrypted-at-rest key/value store, scoped per project with a shared fallback."""

    def __init__(self, connection: sqlite3.Connection, *, key: str | None = None) -> None:
        resolved_key = key if key is not None else os.environ.get(SECRETS_KEY_ENV)
        if not resolved_key:
            raise MissingSecretsKeyError(
                f"{SECRETS_KEY_ENV} is not set. Generate one with "
                "`cuttlefish secrets generate-key` and set it before using secrets."
            )
        try:
            self._fernet = Fernet(resolved_key.encode("ascii"))
        except (ValueError, TypeError) as exc:
            raise InvalidSecretsKeyError(f"{SECRETS_KEY_ENV} is not a valid Fernet key") from exc
        self._conn = connection
        self._conn.execute(_CREATE_TABLE)
        self._conn.execute(_CREATE_AUDIT)
        self._migrate_legacy()
        self._conn.commit()

    def _migrate_legacy(self) -> None:
        """Move an ADR-0006 ``secrets`` table into version 1 of the default environment, each value
        re-wrapped with its context (ADR-0058). The old table is renamed, not dropped."""
        has_legacy = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (_LEGACY_TABLE,)
        ).fetchone()
        if has_legacy is None:
            return
        rows = self._conn.execute("SELECT scope, name, ciphertext FROM secrets").fetchall()
        for scope, name, ciphertext in rows:
            value = self._fernet.decrypt(ciphertext).decode("utf-8")
            self._insert(scope, DEFAULT_ENVIRONMENT, name, 1, value)
        self._conn.execute("ALTER TABLE secrets RENAME TO secrets_v1_migrated")

    def _wrap(self, scope: str, environment: str, name: str, version: int, value: str) -> bytes:
        context = f"{scope}\x1f{environment}\x1f{name}\x1f{version}"
        return self._fernet.encrypt(json.dumps({"c": context, "v": value}).encode("utf-8"))

    def _unwrap(
        self, ciphertext: bytes, scope: str, environment: str, name: str, version: int
    ) -> str:
        envelope = json.loads(self._fernet.decrypt(ciphertext).decode("utf-8"))
        if envelope["c"] != f"{scope}\x1f{environment}\x1f{name}\x1f{version}":
            raise ValueError("a secret's ciphertext does not belong to this row")
        value: str = envelope["v"]
        return value

    def _insert(self, scope: str, environment: str, name: str, version: int, value: str) -> None:
        self._conn.execute(
            "INSERT INTO secret_versions "
            "(scope, environment, name, version, ciphertext, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                scope,
                environment,
                name,
                version,
                self._wrap(scope, environment, name, version, value),
                time.time(),
            ),
        )

    def _latest(self, scope: str, environment: str, name: str) -> int | None:
        row = self._conn.execute(
            "SELECT MAX(version) FROM secret_versions "
            "WHERE scope = ? AND environment = ? AND name = ?",
            (scope, environment, name),
        ).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    @classmethod
    def open(cls, path: Path, *, key: str | None = None) -> SecretsStore:
        """Open (creating if needed) the SQLite file at `path`."""
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path)
        return cls(connection, key=key)

    def close(self) -> None:
        self._conn.close()

    def _audit(self, event: str, scope: str, environment: str, name: str, actor: str) -> None:
        """Append one hash-chained line: what happened to which name, by whom, never a value. The
        caller commits, so a line and the change it records land together."""
        last = self._conn.execute(
            "SELECT hash FROM secret_audit ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        prev = last[0] if last else ""
        at = time.time()
        digest = _chain(prev, at, event, scope, environment, name, actor)
        self._conn.execute(
            "INSERT INTO secret_audit (at, event, scope, environment, name, actor, prev, hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (at, event, scope, environment, name, actor, prev, digest),
        )

    def audit_log(self, limit: int = 100) -> list[dict[str, object]]:
        """The newest `limit` audit lines, newest first."""
        cursor = self._conn.execute(
            "SELECT seq, at, event, scope, environment, name, actor FROM secret_audit "
            "ORDER BY seq DESC LIMIT ?",
            (limit,),
        )
        keys = ("seq", "at", "event", "scope", "environment", "name", "actor")
        return [dict(zip(keys, row, strict=True)) for row in cursor]

    def audit_verify(self) -> int | None:
        """The ``seq`` of the first line that was edited, removed or reordered, or ``None`` when
        the chain holds. Deleting the newest lines leaves no break; keep a copy of the last hash
        elsewhere to catch that."""
        prev = ""
        for seq, at, event, scope, env, name, actor, stored_prev, digest in self._conn.execute(
            "SELECT seq, at, event, scope, environment, name, actor, prev, hash "
            "FROM secret_audit ORDER BY seq"
        ):
            if stored_prev != prev or digest != _chain(prev, at, event, scope, env, name, actor):
                return int(seq)
            prev = digest
        return None

    def set(
        self,
        scope: str,
        name: str,
        value: str,
        environment: str = DEFAULT_ENVIRONMENT,
        *,
        actor: str = LOCAL_ACTOR,
    ) -> int:
        """Encrypt and store `value` as the next version of `scope`/`environment`/`name`."""
        check_environment(environment)
        version = (self._latest(scope, environment, name) or 0) + 1
        self._insert(scope, environment, name, version, value)
        self._audit("set", scope, environment, name, actor)
        self._conn.commit()
        return version

    def _read(self, scope: str, name: str, environment: str) -> str | None:
        version = self._latest(scope, environment, name)
        return None if version is None else self._read_version(scope, name, version, environment)

    def get(
        self,
        scope: str,
        name: str,
        environment: str = DEFAULT_ENVIRONMENT,
        *,
        actor: str = LOCAL_ACTOR,
    ) -> str | None:
        """The newest decrypted value, or `None` if it isn't set. A value shown is audited."""
        value = self._read(scope, name, environment)
        if value is not None:
            self._audit("reveal", scope, environment, name, actor)
            self._conn.commit()
        return value

    def get_version(
        self,
        scope: str,
        name: str,
        version: int,
        environment: str = DEFAULT_ENVIRONMENT,
        *,
        actor: str = LOCAL_ACTOR,
    ) -> str | None:
        value = self._read_version(scope, name, version, environment)
        if value is not None:
            self._audit("reveal", scope, environment, name, actor)
            self._conn.commit()
        return value

    def _read_version(self, scope: str, name: str, version: int, environment: str) -> str | None:
        row = self._conn.execute(
            "SELECT ciphertext FROM secret_versions "
            "WHERE scope = ? AND environment = ? AND name = ? AND version = ?",
            (scope, environment, name, version),
        ).fetchone()
        if row is None:
            return None
        return self._unwrap(row[0], scope, environment, name, version)

    def history(
        self, scope: str, name: str, environment: str = DEFAULT_ENVIRONMENT
    ) -> list[tuple[int, float]]:
        """``(version, created_at)`` newest first -- never values."""
        cursor = self._conn.execute(
            "SELECT version, created_at FROM secret_versions "
            "WHERE scope = ? AND environment = ? AND name = ? ORDER BY version DESC",
            (scope, environment, name),
        )
        return [(int(row[0]), float(row[1])) for row in cursor]

    def rollback(
        self,
        scope: str,
        name: str,
        version: int,
        environment: str = DEFAULT_ENVIRONMENT,
        *,
        actor: str = LOCAL_ACTOR,
    ) -> int:
        """Write version `version`'s value as a new version; later versions are kept."""
        value = self._read_version(scope, name, version, environment)
        if value is None:
            raise KeyError(f"{name} has no version {version}")
        return self.set(scope, name, value, environment, actor=actor)

    def delete(
        self,
        scope: str,
        name: str,
        environment: str = DEFAULT_ENVIRONMENT,
        *,
        actor: str = LOCAL_ACTOR,
    ) -> bool:
        """Remove every version of `scope`/`environment`/`name`. Returns whether anything went."""
        cursor = self._conn.execute(
            "DELETE FROM secret_versions WHERE scope = ? AND environment = ? AND name = ?",
            (scope, environment, name),
        )
        if cursor.rowcount > 0:
            self._audit("delete", scope, environment, name, actor)
        self._conn.commit()
        return cursor.rowcount > 0

    def list_names(self, scope: str, environment: str = DEFAULT_ENVIRONMENT) -> list[str]:
        """Every name set in `scope`/`environment` -- never values."""
        cursor = self._conn.execute(
            "SELECT DISTINCT name FROM secret_versions WHERE scope = ? AND environment = ? "
            "ORDER BY name",
            (scope, environment),
        )
        return [row[0] for row in cursor]

    def environments(self, scope: str) -> list[str]:
        """The environments that hold at least one secret in `scope`, `default` first."""
        cursor = self._conn.execute(
            "SELECT DISTINCT environment FROM secret_versions WHERE scope = ?", (scope,)
        )
        found = {row[0] for row in cursor} | {DEFAULT_ENVIRONMENT}
        return [DEFAULT_ENVIRONMENT, *sorted(found - {DEFAULT_ENVIRONMENT})]

    def all_versions(self, *, actor: str = LOCAL_ACTOR) -> list[tuple[str, str, str, int, str]]:
        """Every ``(scope, environment, name, version, value)``, decrypted, for a backup. Audited
        as one ``backup`` line."""
        rows = self._conn.execute(
            "SELECT scope, environment, name, version FROM secret_versions "
            "ORDER BY scope, environment, name, version"
        ).fetchall()
        out = [
            (r[0], r[1], r[2], int(r[3]), self._read_version(r[0], r[2], int(r[3]), r[1]))
            for r in rows
        ]
        self._audit("backup", SHARED_SCOPE, DEFAULT_ENVIRONMENT, "*", actor)
        self._conn.commit()
        return [(a, b, c, d, e) for a, b, c, d, e in out if e is not None]

    def restore_versions(
        self, rows: Sequence[tuple[str, str, str, int, str]], *, actor: str = LOCAL_ACTOR
    ) -> None:
        """Write `rows` (from :meth:`all_versions`) into an empty store, all or none."""
        if self._conn.execute("SELECT 1 FROM secret_versions LIMIT 1").fetchone() is not None:
            raise ValueError("restore needs an empty secrets store")
        try:
            for scope, environment, name, version, value in rows:
                check_environment(environment)
                check_name(name)
                self._insert(scope, environment, name, version, value)
            self._audit("restore", SHARED_SCOPE, DEFAULT_ENVIRONMENT, "*", actor)
        except Exception:
            self._conn.rollback()
            raise
        self._conn.commit()

    def visible_names(self, project: str, environment: str = DEFAULT_ENVIRONMENT) -> list[str]:
        """Every name `resolve` could return for `project` in `environment`, never values."""
        found: set[str] = set()
        for scope in (project, SHARED_SCOPE):
            for env in (environment, DEFAULT_ENVIRONMENT):
                found.update(self.list_names(scope, env))
        return sorted(found)

    def resolve(
        self,
        project: str,
        names: Sequence[str],
        environment: str = DEFAULT_ENVIRONMENT,
        *,
        actor: str | None = None,
    ) -> dict[str, str]:
        """`name -> value` for every one of `names` found, looking in order at the project's
        `environment`, the project's default, the shared `environment`, the shared default. A name
        found nowhere is absent, not an error; whether that fails a task is the caller's call."""
        order: list[tuple[str, str]] = []
        for scope in (project, SHARED_SCOPE):
            for env in (environment, DEFAULT_ENVIRONMENT):
                if (scope, env) not in order:
                    order.append((scope, env))
        resolved: dict[str, str] = {}
        for name in names:
            for scope, env in order:
                value = self._read(scope, name, env)
                if value is not None:
                    resolved[name] = value
                    self._audit("resolve", scope, env, name, actor or f"agent:{project}")
                    break
        self._conn.commit()
        return resolved


def _chain(prev: str, at: float, *fields: str) -> str:
    return hashlib.sha256("\x1f".join([prev, repr(at), *fields]).encode("utf-8")).hexdigest()


class LayeredSecrets:
    """Several stores read as one, earliest first: a name found in an earlier store wins. The
    daemon reads its central store, then the project folder's own (what ``cuttlefish secrets``
    wrote there), so a secret set before the dashboard had a screen keeps working."""

    def __init__(self, *stores: SecretsStore) -> None:
        self._stores = stores

    def resolve(
        self, project: str, names: Sequence[str], environment: str = DEFAULT_ENVIRONMENT
    ) -> dict[str, str]:
        resolved: dict[str, str] = {}
        for store in self._stores:
            missing = [name for name in names if name not in resolved]
            if not missing:
                break
            resolved.update(store.resolve(project, missing, environment))
        return resolved

    def close(self) -> None:
        for store in self._stores:
            store.close()
