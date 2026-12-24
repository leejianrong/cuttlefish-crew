"""Real process/container containment for the kopicode delegation (ADR-0002).

Not wired into the delegation yet — see `docs/SLICES.md` V2 and this package's
own modules for what's built and what's still ahead.
"""

from __future__ import annotations

from cuttlefish.sandbox.container import ContainerSandboxProvider, DockerNotAvailableError
from cuttlefish.sandbox.provider import (
    ExecResult,
    SandboxError,
    SandboxHandle,
    SandboxProvider,
    SandboxSpec,
    SnapshotHandle,
    StreamingSandboxProvider,
)


def __getattr__(name: str) -> object:
    """The e2b provider needs the optional ``e2b`` extra, so it loads only when asked for."""
    if name in ("E2bSandboxProvider", "MissingApiKeyError"):
        from cuttlefish.sandbox import e2b

        return getattr(e2b, name)
    raise AttributeError(name)


__all__ = [
    "ContainerSandboxProvider",
    "DockerNotAvailableError",
    "E2bSandboxProvider",
    "ExecResult",
    "MissingApiKeyError",
    "SandboxError",
    "SandboxHandle",
    "SandboxProvider",
    "SandboxSpec",
    "SnapshotHandle",
    "StreamingSandboxProvider",
]
