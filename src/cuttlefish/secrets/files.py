"""File secrets (CUT-324): a secret whose name ends in ``_FILE`` is a file, not a variable.

Keys and certificates are files. ``DEPLOY_KEY_FILE`` holds the PEM text in the store; the agent
is handed ``DEPLOY_KEY_FILE=/tmp/cuttlefish-secrets-<pid>-xxxx/DEPLOY_KEY_FILE``, a 0600 file in a
0700 directory, and the directory is removed when the round ends. The decrypted text is only ever a
local value inside the delegation task (ADR-0006); it never becomes a task argument or result.

A killed process cannot clean up after itself, so each directory carries its owner's pid and the
next round sweeps the ones whose owner is gone.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

FILE_SUFFIX = "_FILE"
_PREFIX = "cuttlefish-secrets-"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def sweep(base: Path) -> None:
    """Remove the directories a dead process left in `base`."""
    for entry in base.glob(f"{_PREFIX}*"):
        pid = entry.name.removeprefix(_PREFIX).split("-", 1)[0]
        if pid.isdigit() and not _alive(int(pid)):
            shutil.rmtree(entry, ignore_errors=True)


@contextmanager
def materialized(
    secrets: Mapping[str, str], *, base: Path | None = None
) -> Iterator[dict[str, str]]:
    """`secrets` with each ``*_FILE`` value replaced by the path of a temporary file holding it.

    The files are gone when the block exits, however it exits."""
    out = dict(secrets)
    names = [name for name in secrets if name.endswith(FILE_SUFFIX)]
    if not names:
        yield out
        return
    root = base or Path(tempfile.gettempdir())
    sweep(root)
    directory = Path(tempfile.mkdtemp(prefix=f"{_PREFIX}{os.getpid()}-", dir=root))
    try:
        for name in names:
            path = directory / name
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(secrets[name].rstrip("\n") + "\n")  # ssh rejects a key without it
            out[name] = str(path)
        yield out
    finally:
        shutil.rmtree(directory, ignore_errors=True)
