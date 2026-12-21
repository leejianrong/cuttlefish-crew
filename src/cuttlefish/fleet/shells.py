"""The open shells on this machine (CUT-319): who has one, in which project, since when, and a way
to end it. Held in memory only; a shell is a live websocket, so nothing here outlives the daemon."""

from __future__ import annotations

import asyncio
import itertools
import time
from dataclasses import dataclass, field


@dataclass
class OpenShell:
    id: str
    project_id: str
    device: str
    opened: float = field(default_factory=time.time)
    ended: asyncio.Event = field(default_factory=asyncio.Event)

    def as_json(self) -> dict[str, object]:
        return {
            "id": self.id,
            "project_id": self.project_id,
            "device": self.device,
            "age_s": int(time.time() - self.opened),
        }


class ShellRegistry:
    def __init__(self) -> None:
        self._open: dict[str, OpenShell] = {}
        self._ids = itertools.count(1)

    def add(self, project_id: str, device: str) -> OpenShell:
        shell = OpenShell(f"sh{next(self._ids)}", project_id, device)
        self._open[shell.id] = shell
        return shell

    def remove(self, shell: OpenShell) -> None:
        self._open.pop(shell.id, None)

    def list(self) -> list[dict[str, object]]:
        return [shell.as_json() for shell in self._open.values()]

    def kill(self, shell_id: str) -> bool:
        shell = self._open.get(shell_id)
        if shell is None:
            return False
        shell.ended.set()
        return True

    def kill_device(self, device: str) -> int:
        """End every open shell a device holds (its revocation). Returns how many."""
        found = [s for s in self._open.values() if s.device == device]
        for shell in found:
            shell.ended.set()
        return len(found)
