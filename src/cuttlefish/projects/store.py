"""A `Project`'s stable identity, outside any single project's own `.cuttlefish/` (ADR-0009).

``~/.cuttlefish/projects.db`` — deliberately *not* colocated with any project
directory's own state (`secrets.db`, `episodic.db`, satay's own `.satay/`, all still
rooted at that project's own `--root`/cwd, unchanged by this module): a fleet daemon
overseeing many projects needs one registry that outlives, and isn't rooted in, any
single one of them.

A role's own ``persona`` is durable here (docs/QUESTIONS.md Q31); its task text is not
— that stays as ephemeral as today's ``--role NAME:TASK_TEXT`` (ADR-0007), composed
fresh each time a team starts (`cuttlefish.fleet`).
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from cuttlefish.environment import DEFAULT_PREPARE_MODE
from cuttlefish.permissions import DEFAULT_MODE


def default_projects_db() -> Path:
    """``~/.cuttlefish/projects.db`` — hardcoded this slice, no env override yet
    (docs/QUESTIONS.md Q47): a concrete need for more than one registry per
    operator machine hasn't shown up, so this isn't built ahead of one.

    A function, not a module-level constant: `Path.home()` resolved once at import
    time would freeze whatever `HOME` happened to be when `cuttlefish` first
    imported this module, the same reason `cuttlefish.config.secrets_db_path`
    resolves its own default fresh on every call rather than once at import time.
    """
    return Path.home() / ".cuttlefish" / "projects.db"


_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    root TEXT NOT NULL,
    secrets_scope TEXT NOT NULL,
    roles_json TEXT NOT NULL,
    last_team_id TEXT,
    allow_json TEXT NOT NULL DEFAULT '[]',
    last_team_roles_json TEXT NOT NULL DEFAULT '[]',
    last_team_require_approval INTEGER NOT NULL DEFAULT 0,
    max_tokens INTEGER,
    max_cost_usd REAL,
    backend TEXT,
    mode TEXT,
    presets_json TEXT,
    env_prepare TEXT,
    limits_json TEXT,
    terminal_command TEXT,
    worktree_per_goal INTEGER NOT NULL DEFAULT 0,
    delegate_approvals INTEGER,
    manager_allowed INTEGER NOT NULL DEFAULT 1,
    tags_json TEXT,
    decision_wait_minutes INTEGER,
    worker_id TEXT,
    worker_team_open INTEGER NOT NULL DEFAULT 0,
    worker_handover TEXT,
    worktree_share_json TEXT,
    continue_after_reset INTEGER NOT NULL DEFAULT 1
)
"""

#: `allow_json` was added after slice D1 shipped -- an operator's existing,
#: on-disk `projects.db` predates it. `CREATE TABLE IF NOT EXISTS` alone would
#: leave that column missing on every such file; `ProjectStore.__init__` runs
#: this once, guarded by `PRAGMA table_info`, so a fresh database (which already
#: has the column from `_CREATE_TABLE`) is a harmless no-op.
_ADD_ALLOW_COLUMN = "ALTER TABLE projects ADD COLUMN allow_json TEXT NOT NULL DEFAULT '[]'"

#: `last_team_roles_json` was added for KAN-1703/ADR-0010 -- a daemon restart can
#: only resume `last_team_id` if it can rebuild the *identical* `TeamInput` that
#: run started with (satay's own resume primitive drives on whatever
#: `workflow_input` this call passes, not something it rehydrates from the
#: journal itself); persisting each role's already-composed text/allow at start
#: time is the only durable place that input can come from after a restart.
#: Migrated the same way `allow_json` was.
_ADD_LAST_TEAM_ROLES_COLUMN = (
    "ALTER TABLE projects ADD COLUMN last_team_roles_json TEXT NOT NULL DEFAULT '[]'"
)

#: `last_team_require_approval` was added for KAN-1711 -- the same resume-fidelity
#: reason `last_team_roles_json` was: `TeamInput.require_approval` is team-wide
#: config a daemon restart must rebuild identically, not something the journal
#: itself records. Migrated the same way.
_ADD_LAST_TEAM_REQUIRE_APPROVAL_COLUMN = (
    "ALTER TABLE projects ADD COLUMN last_team_require_approval INTEGER NOT NULL DEFAULT 0"
)

#: `max_tokens`/`max_cost_usd` were added for KAN-1712/ADR-0017 -- a project's own
#: run-scoped usage ceiling (Q53's own precedent: reviewed once here, not retyped
#: per `FleetDaemon.start` call, since a daemon-started team has no CLI flag of its
#: own to carry it). Both nullable and default `NULL` ("no ceiling") rather than a
#: migrated `NOT NULL DEFAULT 0` -- `0` is a real, meaningful configuration here
#: (`cuttlefish.budget.exceeded`'s own docstring), so an existing row predating
#: this column must decode to "unset," never to "stop immediately."
_ADD_MAX_TOKENS_COLUMN = "ALTER TABLE projects ADD COLUMN max_tokens INTEGER"
_ADD_MAX_COST_USD_COLUMN = "ALTER TABLE projects ADD COLUMN max_cost_usd REAL"

#: `backend` was added for KAN-1809 -- a project's own default agent backend,
#: nullable and defaulting to `NULL` ("use `CUTTLEFISH_AGENT_BACKEND`"), so an
#: existing row keeps its exact prior behaviour. A role's own backend lives inside
#: `roles_json`, which needed no migration.
_ADD_BACKEND_COLUMN = "ALTER TABLE projects ADD COLUMN backend TEXT"

#: `mode` was added for V4-C/ADR-0025 -- the project's permission mode, nullable and read as
#: "standard" when `NULL`, so an existing row keeps its exact prior behaviour.
_ADD_MODE_COLUMN = "ALTER TABLE projects ADD COLUMN mode TEXT"

#: `presets_json` was added for V4-F -- the command groups a project has switched on (a JSON
#: list of preset names). `NULL` means the defaults, so an existing row is unchanged.
_ADD_PRESETS_COLUMN = "ALTER TABLE projects ADD COLUMN presets_json TEXT"

#: `env_prepare` was added for V5-E3/ADR-0029 -- whether cuttlefish installs a project's
#: dependencies before a team starts: `ask` (the default), `auto`, or `off`. `NULL` reads as `ask`,
#: so an existing row keeps asking rather than installing on its own.
_ADD_ENV_PREPARE_COLUMN = "ALTER TABLE projects ADD COLUMN env_prepare TEXT"

#: `limits_json` was added for V5-limit-settings/ADR-0030 -- the project's own limits (turns,
#: token budget, context, time per round, continuations, rounds with no change) as a JSON object.
#: `NULL` is none set, so an existing row keeps reading the environment's values.
_ADD_LIMITS_COLUMN = "ALTER TABLE projects ADD COLUMN limits_json TEXT"

#: `terminal_command` was added for CUT-233/ADR-0047 -- a shell command the project's tmux agent
#: session runs instead of one of the three known tools. `NULL` is none, so a row is unchanged.
_ADD_TERMINAL_COMMAND_COLUMN = "ALTER TABLE projects ADD COLUMN terminal_command TEXT"

#: `worktree_per_goal` was added for CUT-238/ADR-0048.
_ADD_WORKTREE_COLUMN = (
    "ALTER TABLE projects ADD COLUMN worktree_per_goal INTEGER NOT NULL DEFAULT 0"
)

#: `delegate_approvals` was added for CUT-259: `NULL` follows the daemon, 1 and 0 override.
_ADD_DELEGATE_APPROVALS_COLUMN = "ALTER TABLE projects ADD COLUMN delegate_approvals INTEGER"

#: `manager_allowed` was added for CUT-255: whether the manager credential may act on this project.
#: Every existing row stays reachable.
_ADD_MANAGER_ALLOWED_COLUMN = (
    "ALTER TABLE projects ADD COLUMN manager_allowed INTEGER NOT NULL DEFAULT 1"
)

#: `tags_json` was added for CUT-191 -- free-form labels a person groups and filters projects by (a
#: JSON list). `NULL` is no tags, so an existing row is unchanged.
_ADD_TAGS_COLUMN = "ALTER TABLE projects ADD COLUMN tags_json TEXT"

#: `decision_wait_minutes` was added for CUT-185: how long a builder's decision waits for a person
#: before its recommended option is taken. `NULL` is never.
_ADD_DECISION_WAIT_COLUMN = "ALTER TABLE projects ADD COLUMN decision_wait_minutes INTEGER"

#: `worker_id` was added for CUT-206/ADR-0057: the worker machine the project's teams run on.
#: `NULL` is this machine, so a row is unchanged.
_ADD_WORKER_COLUMN = "ALTER TABLE projects ADD COLUMN worker_id TEXT"

#: CUT-207: `worker_team_open` is set while the project's last team is out on a worker, so a
#: controller restart can pick it back up; `worker_handover` is what a person must know before the
#: project's code goes to another machine (work the last worker may still hold unpushed).
_ADD_WORKER_TEAM_OPEN_COLUMN = (
    "ALTER TABLE projects ADD COLUMN worker_team_open INTEGER NOT NULL DEFAULT 0"
)
_ADD_WORKER_HANDOVER_COLUMN = "ALTER TABLE projects ADD COLUMN worker_handover TEXT"

#: CUT-296: `{"dirs": [...], "files": [...]}`, what a goal's worktree links and copies from the
#: checkout. `NULL` is nothing, so a row is unchanged.
_ADD_WORKTREE_SHARE_COLUMN = "ALTER TABLE projects ADD COLUMN worktree_share_json TEXT"

#: `continue_after_reset` was added for CUT-299: whether Autopilot sends its "continue" to a builder
#: that stopped on a usage limit, once the window resets. On unless a person turns it off.
_ADD_CONTINUE_AFTER_RESET_COLUMN = (
    "ALTER TABLE projects ADD COLUMN continue_after_reset INTEGER NOT NULL DEFAULT 1"
)

MAX_TAGS = 10
MAX_TAG_LENGTH = 24


def normalise_tags(raw: Sequence[str]) -> tuple[str, ...]:
    """Trimmed, spaces collapsed, no empties, no repeats (case-insensitive, first spelling kept).
    Raises ``ValueError`` for too many tags or one that is too long."""
    tags: list[str] = []
    for tag in raw:
        clean = " ".join(tag.split())
        if not clean or clean.lower() in {t.lower() for t in tags}:
            continue
        if len(clean) > MAX_TAG_LENGTH:
            raise ValueError(f"a tag is at most {MAX_TAG_LENGTH} characters: {clean!r}")
        tags.append(clean)
    if len(tags) > MAX_TAGS:
        raise ValueError(f"a project has at most {MAX_TAGS} tags")
    return tuple(tags)


@dataclass(frozen=True, slots=True)
class RoleDefinition:
    """One role's durable identity: a name and a persona (voice/personality, Q31).

    Never task text — a role's task is supplied fresh each time a team starts.
    """

    name: str
    persona: str = ""
    backend: str | None = None
    #: ``"read-only"`` restricts the role's shell to inspection (roles.py, ADR-0024); ``None``
    #: is the project's normal access.
    access: str | None = None
    #: This role's own limits (``cuttlefish.limits``), laid over the project's. Empty inherits.
    limits: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PersistedRole:
    """One role's task text and policy exactly as composed when `last_team_id`
    last started (ADR-0010/KAN-1703) — durable only so a daemon restart can
    resume that run with the identical `TeamInput` satay's own resume-by-run_id
    primitive needs, never surfaced as a project's own reusable role definition.
    `RoleDefinition` above stays the persona-only, task-text-free durable role;
    ADR-0009's own reasoning for why task text is ephemeral is unchanged — this
    is a resume checkpoint, not a second place task text lives on purpose.
    """

    name: str
    text: str
    allow: tuple[tuple[str, ...], ...] = field(default_factory=tuple)
    backend: str | None = None
    access: str | None = None
    presets: tuple[str, ...] | None = None
    limits: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Project:
    """A project's stable identity (Q38's own deferral target, resolved by ADR-0009).

    ``secrets_scope`` carries forward exactly the meaning `--project NAME` already had
    (docs/QUESTIONS.md Q38) — defaulting to ``name`` so a project registered against an
    existing checkout keeps reading whatever `SecretsStore` scope it already used.

    ``allow`` is durable here for the same reason ``persona`` is (Q31, Q53): a
    project's trusted shell-command set is reviewed once, not retyped per
    `FleetDaemon.start` call — a daemon-launched team has no CLI `--allow` flag
    of its own to carry it. Defaults to ``()``: nothing declared on top of the
    built-in dev presets (ADR-0023).
    """

    id: str
    name: str
    root: str
    secrets_scope: str
    roles: tuple[RoleDefinition, ...] = field(default_factory=tuple)
    last_team_id: str | None = None
    allow: tuple[tuple[str, ...], ...] = field(default_factory=tuple)
    last_team_roles: tuple[PersistedRole, ...] = field(default_factory=tuple)
    last_team_require_approval: bool = False
    max_tokens: int | None = None
    max_cost_usd: float | None = None
    backend: str | None = None
    #: The project's permission mode (ask-first, standard or auto; ADR-0025). A role's own
    #: `access` overrides it.
    mode: str = DEFAULT_MODE
    #: The command groups switched on (names from `delegate.presets.PRESETS`), or `None` for
    #: the defaults. `allow` is what is declared on top of them.
    presets: tuple[str, ...] | None = None
    #: Whether cuttlefish installs dependencies before a team starts: `ask`, `auto` or `off`.
    env_prepare: str = DEFAULT_PREPARE_MODE
    #: The project's own limits (``cuttlefish.limits``); a role's override them, the
    #: environment fills what neither sets.
    limits: Mapping[str, int] = field(default_factory=dict)
    #: A command to run in the project's tmux agent session instead of a known backend
    #: (ADR-0047). cuttlefish has no status integration for it: no chat, goal or Needs you.
    terminal_command: str | None = None
    #: Whether each goal given to the builder runs in its own git worktree and branch
    #: (ADR-0048). Off by default: the builder works in the project's own checkout.
    worktree_per_goal: bool = False
    #: Wake the manager for this project's permission requests (ADR-0053). ``None`` follows
    #: ``CUTTLEFISH_DELEGATE_APPROVALS``; ``True``/``False`` override it for this project.
    delegate_approvals: bool | None = None
    #: Whether the manager credential may read, steer or answer for this project (CUT-255).
    manager_allowed: bool = True
    #: Free-form labels to group and filter projects by (CUT-191), such as `client:acme`.
    tags: tuple[str, ...] = ()
    #: How long a builder's decision waits before its recommended option is taken for the
    #: person (CUT-185). ``None``: it waits for you with no limit.
    decision_wait_minutes: int | None = None
    #: The worker machine this project's teams run on (ADR-0057); `None` runs here.
    worker_id: str | None = None
    #: The last team is out on `worker_id` and has not ended (CUT-207).
    worker_team_open: bool = False
    #: Unpushed or unknown work left on a worker, to show before the code moves (CUT-207).
    worker_handover: str | None = None
    #: Autopilot continues the builder when a usage limit resets (CUT-299); a project can opt out.
    continue_after_reset: bool = True
    #: Ignored directories to link into, and files to copy into, each goal's worktree (CUT-296,
    #: ADR-0048). Both empty by default: nothing is shared until a person says so.
    worktree_share_dirs: tuple[str, ...] = ()
    worktree_copy_files: tuple[str, ...] = ()

    def role(self, name: str) -> RoleDefinition | None:
        """The registered role definition named `name`, or `None` if this project
        never declared one. The daemon refuses to start an unregistered role when the project
        has registered roles (`FleetDaemon.start`)."""
        for candidate in self.roles:
            if candidate.name == name:
                return candidate
        return None


class ProjectRootError(ValueError):
    """A project's root is not a directory that exists."""


def check_root(root: str) -> None:
    """Raise :class:`ProjectRootError` saying what is wrong with ``root``, or return."""
    path = Path(root)
    if not path.exists():
        raise ProjectRootError(f"project root {root!r} does not exist")
    if not path.is_dir():
        raise ProjectRootError(f"project root {root!r} is not a directory")


class ProjectRootInUseError(ValueError):
    """Another project is already registered on this root."""


def check_root_free(root: str, projects: list[Project]) -> None:
    """Raise :class:`ProjectRootInUseError` naming the project already on ``root``. Two projects
    on one folder share its ``.cuttlefish/`` and ``.satay/`` and the kopicode lock."""
    wanted = Path(root).resolve()
    for project in projects:
        if Path(project.root).resolve() == wanted:
            raise ProjectRootInUseError(
                f"project root {root!r} is already used by project {project.name!r} ({project.id})"
            )


class ProjectNotFoundError(LookupError):
    """No project with the given id is registered."""


def _encode_roles(roles: tuple[RoleDefinition, ...]) -> str:
    return json.dumps(
        [
            {
                "name": r.name,
                "persona": r.persona,
                **({"backend": r.backend} if r.backend else {}),
                **({"access": r.access} if r.access else {}),
                **({"limits": dict(r.limits)} if r.limits else {}),
            }
            for r in roles
        ]
    )


def _decode_roles(raw: str) -> tuple[RoleDefinition, ...]:
    return tuple(
        RoleDefinition(
            name=r["name"],
            persona=r.get("persona", ""),
            backend=r.get("backend"),
            access=r.get("access"),
            limits=r.get("limits") or {},
        )
        for r in json.loads(raw)
    )


def _decode_presets(raw: str | None) -> tuple[str, ...] | None:
    return None if raw is None else tuple(json.loads(raw))


def _share_part(raw: str | None, key: str) -> tuple[str, ...]:
    """One list of the worktree-share setting, or nothing for a missing or damaged value."""
    try:
        value = json.loads(raw)[key] if raw else []
    except (ValueError, KeyError, TypeError):
        return ()
    return tuple(v for v in value if isinstance(v, str)) if isinstance(value, list) else ()


def _encode_allow(allow: tuple[tuple[str, ...], ...]) -> str:
    return json.dumps([list(command) for command in allow])


def _decode_allow(raw: str) -> tuple[tuple[str, ...], ...]:
    return tuple(tuple(command) for command in json.loads(raw))


def _encode_persisted_roles(roles: tuple[PersistedRole, ...]) -> str:
    return json.dumps(
        [
            {
                "name": r.name,
                "text": r.text,
                "allow": [list(c) for c in r.allow],
                **({"backend": r.backend} if r.backend else {}),
                **({"access": r.access} if r.access else {}),
                **({"presets": list(r.presets)} if r.presets is not None else {}),
                **({"limits": dict(r.limits)} if r.limits else {}),
            }
            for r in roles
        ]
    )


def _decode_persisted_roles(raw: str) -> tuple[PersistedRole, ...]:
    return tuple(
        PersistedRole(
            name=r["name"],
            text=r["text"],
            allow=tuple(tuple(c) for c in r.get("allow", [])),
            backend=r.get("backend"),
            access=r.get("access"),
            presets=tuple(r["presets"]) if r.get("presets") is not None else None,
            limits=r.get("limits") or {},
        )
        for r in json.loads(raw)
    )


def _row_to_project(row: sqlite3.Row) -> Project:
    return Project(
        id=row["id"],
        name=row["name"],
        root=row["root"],
        secrets_scope=row["secrets_scope"],
        roles=_decode_roles(row["roles_json"]),
        last_team_id=row["last_team_id"],
        allow=_decode_allow(row["allow_json"]),
        last_team_roles=_decode_persisted_roles(row["last_team_roles_json"]),
        last_team_require_approval=bool(row["last_team_require_approval"]),
        max_tokens=row["max_tokens"],
        max_cost_usd=row["max_cost_usd"],
        backend=row["backend"],
        mode=row["mode"] or DEFAULT_MODE,
        presets=_decode_presets(row["presets_json"]),
        env_prepare=row["env_prepare"] or DEFAULT_PREPARE_MODE,
        limits=json.loads(row["limits_json"]) if row["limits_json"] else {},
        terminal_command=row["terminal_command"],
        worktree_per_goal=bool(row["worktree_per_goal"]),
        delegate_approvals=None
        if row["delegate_approvals"] is None
        else bool(row["delegate_approvals"]),
        manager_allowed=bool(row["manager_allowed"]),
        tags=tuple(json.loads(row["tags_json"])) if row["tags_json"] else (),
        decision_wait_minutes=row["decision_wait_minutes"],
        worker_id=row["worker_id"],
        worker_team_open=bool(row["worker_team_open"]),
        worker_handover=row["worker_handover"],
        continue_after_reset=bool(row["continue_after_reset"]),
        worktree_share_dirs=_share_part(row["worktree_share_json"], "dirs"),
        worktree_copy_files=_share_part(row["worktree_share_json"], "files"),
    )


class ProjectStore:
    """The `Project` registry — one row per registered project, id-addressed."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._conn = connection
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(_CREATE_TABLE)
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(projects)")}
        if "allow_json" not in columns:
            self._conn.execute(_ADD_ALLOW_COLUMN)
        if "last_team_roles_json" not in columns:
            self._conn.execute(_ADD_LAST_TEAM_ROLES_COLUMN)
        if "last_team_require_approval" not in columns:
            self._conn.execute(_ADD_LAST_TEAM_REQUIRE_APPROVAL_COLUMN)
        if "max_tokens" not in columns:
            self._conn.execute(_ADD_MAX_TOKENS_COLUMN)
        if "max_cost_usd" not in columns:
            self._conn.execute(_ADD_MAX_COST_USD_COLUMN)
        if "backend" not in columns:
            self._conn.execute(_ADD_BACKEND_COLUMN)
        if "mode" not in columns:
            self._conn.execute(_ADD_MODE_COLUMN)
        if "presets_json" not in columns:
            self._conn.execute(_ADD_PRESETS_COLUMN)
        if "env_prepare" not in columns:
            self._conn.execute(_ADD_ENV_PREPARE_COLUMN)
        if "limits_json" not in columns:
            self._conn.execute(_ADD_LIMITS_COLUMN)
        if "terminal_command" not in columns:
            self._conn.execute(_ADD_TERMINAL_COMMAND_COLUMN)
        if "worktree_per_goal" not in columns:
            self._conn.execute(_ADD_WORKTREE_COLUMN)
        if "delegate_approvals" not in columns:
            self._conn.execute(_ADD_DELEGATE_APPROVALS_COLUMN)
        if "manager_allowed" not in columns:
            self._conn.execute(_ADD_MANAGER_ALLOWED_COLUMN)
        if "tags_json" not in columns:
            self._conn.execute(_ADD_TAGS_COLUMN)
        if "decision_wait_minutes" not in columns:
            self._conn.execute(_ADD_DECISION_WAIT_COLUMN)
        if "worker_id" not in columns:
            self._conn.execute(_ADD_WORKER_COLUMN)
        if "worker_team_open" not in columns:
            self._conn.execute(_ADD_WORKER_TEAM_OPEN_COLUMN)
        if "worker_handover" not in columns:
            self._conn.execute(_ADD_WORKER_HANDOVER_COLUMN)
        if "continue_after_reset" not in columns:
            self._conn.execute(_ADD_CONTINUE_AFTER_RESET_COLUMN)
        if "worktree_share_json" not in columns:
            self._conn.execute(_ADD_WORKTREE_SHARE_COLUMN)
        self._conn.commit()

    @classmethod
    def open(cls, path: Path | None = None) -> ProjectStore:
        """Open (creating if needed) the SQLite file at `path` (default:
        :func:`default_projects_db`).

        ``check_same_thread=False``: the fleet daemon's FastAPI routes (ADR-0009)
        run this store's synchronous calls from whatever thread the ASGI server
        dispatches a request on -- a real production `cuttlefish serve` process is
        single-threaded (uvicorn's own asyncio loop), but its own `TestClient`
        (used in tests) dispatches through a background thread, and sqlite3's
        default same-thread check would reject that unconditionally. Every actual
        access still goes through this one connection sequentially -- sqlite3's own
        global lock, not Python's same-thread check, is what makes that safe.
        """
        resolved = path if path is not None else default_projects_db()
        resolved.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(resolved, check_same_thread=False)
        return cls(connection)

    def close(self) -> None:
        self._conn.close()

    def register(
        self,
        *,
        name: str,
        root: str,
        secrets_scope: str | None = None,
        roles: tuple[RoleDefinition, ...] = (),
        allow: tuple[tuple[str, ...], ...] = (),
        max_tokens: int | None = None,
        max_cost_usd: float | None = None,
        backend: str | None = None,
        mode: str = DEFAULT_MODE,
        presets: tuple[str, ...] | None = None,
        terminal_command: str | None = None,
    ) -> Project:
        """Register a new project. `secrets_scope` defaults to `name` (Q38). Does not check that
        `root` exists (`check_root` is for the CLI and HTTP routes a person types it into)."""
        project = Project(
            id=uuid.uuid4().hex,
            name=name,
            root=root,
            secrets_scope=secrets_scope if secrets_scope is not None else name,
            roles=roles,
            allow=allow,
            max_tokens=max_tokens,
            max_cost_usd=max_cost_usd,
            backend=backend,
            mode=mode,
            presets=presets,
            terminal_command=terminal_command,
        )
        self._conn.execute(
            "INSERT INTO projects "
            "(id, name, root, secrets_scope, roles_json, last_team_id, allow_json, "
            "last_team_roles_json, max_tokens, max_cost_usd, backend, mode, presets_json, "
            "terminal_command) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project.id,
                project.name,
                project.root,
                project.secrets_scope,
                _encode_roles(project.roles),
                project.last_team_id,
                _encode_allow(project.allow),
                _encode_persisted_roles(project.last_team_roles),
                project.max_tokens,
                project.max_cost_usd,
                project.backend,
                project.mode,
                None if project.presets is None else json.dumps(list(project.presets)),
                project.terminal_command,
            ),
        )
        self._conn.commit()
        return project

    def get(self, project_id: str) -> Project:
        row = self._conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            raise ProjectNotFoundError(project_id)
        return _row_to_project(row)

    def list(self) -> list[Project]:
        cursor = self._conn.execute("SELECT * FROM projects ORDER BY name")
        return [_row_to_project(row) for row in cursor]

    def update_roles(self, project_id: str, roles: tuple[RoleDefinition, ...]) -> Project:
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute(
            "UPDATE projects SET roles_json = ? WHERE id = ?", (_encode_roles(roles), project_id)
        )
        self._conn.commit()
        return self.get(project_id)

    def update_allow(self, project_id: str, allow: tuple[tuple[str, ...], ...]) -> Project:
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute(
            "UPDATE projects SET allow_json = ? WHERE id = ?", (_encode_allow(allow), project_id)
        )
        self._conn.commit()
        return self.get(project_id)

    def add_allow(self, project_id: str, entry: tuple[str, ...]) -> Project:
        """Append one command to the project's own, unless it is already there (an "Always
        allow" answered in Needs you, ADR-0028)."""
        project = self.get(project_id)
        if entry in project.allow:
            return project
        return self.update_allow(project_id, (*project.allow, entry))

    def update_mode(self, project_id: str, mode: str) -> Project:
        """Set this project's permission mode (V4-C/ADR-0025), applied the next time the team starts
        (the daemon composes each role's settings once, at start)."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute("UPDATE projects SET mode = ? WHERE id = ?", (mode, project_id))
        self._conn.commit()
        return self.get(project_id)

    def update_env_prepare(self, project_id: str, setting: str) -> Project:
        """Set whether cuttlefish installs this project's dependencies before a team starts
        (V5-E3/ADR-0029): `ask`, `auto` or `off`. The caller validates `setting`."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute(
            "UPDATE projects SET env_prepare = ? WHERE id = ?", (setting, project_id)
        )
        self._conn.commit()
        return self.get(project_id)

    def update_limits(self, project_id: str, limits: Mapping[str, int]) -> Project:
        """Set the project's own limits (an empty mapping clears them, so every limit reads the
        environment again). The caller validates them (``limits.validate_limits``). A team
        already running keeps the values it started with."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute(
            "UPDATE projects SET limits_json = ? WHERE id = ?",
            (json.dumps(dict(limits)) if limits else None, project_id),
        )
        self._conn.commit()
        return self.get(project_id)

    def update_presets(self, project_id: str, presets: tuple[str, ...] | None) -> Project:
        """Set the project's command groups (`None` restores the defaults). Like the mode, it
        applies the next time the team starts."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute(
            "UPDATE projects SET presets_json = ? WHERE id = ?",
            (None if presets is None else json.dumps(list(presets)), project_id),
        )
        self._conn.commit()
        return self.get(project_id)

    def update_worker(self, project_id: str, worker_id: str | None) -> Project:
        """Place the project's teams on a worker machine, or back on this one (`None`). Applies to
        the next team."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute(
            "UPDATE projects SET worker_id = ? WHERE id = ?", (worker_id, project_id)
        )
        self._conn.commit()
        return self.get(project_id)

    def set_worker_team(
        self,
        project_id: str,
        *,
        is_open: bool | None = None,
        handover: str | Literal["keep"] | None = "keep",
    ) -> None:
        """Record that the project's last team is out on its worker (`is_open`) or over, and what
        its worker may still hold that is not pushed (`handover`; `None` clears it). What is left
        out is not changed."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        if is_open is not None:
            self._conn.execute(
                "UPDATE projects SET worker_team_open = ? WHERE id = ?", (int(is_open), project_id)
            )
        if handover != "keep":
            self._conn.execute(
                "UPDATE projects SET worker_handover = ? WHERE id = ?", (handover, project_id)
            )
        self._conn.commit()

    def unplace_worker(self, worker_id: str) -> Sequence[str]:
        """A worker was removed: every project placed on it runs here again. Returns their ids."""
        ids = [
            row["id"]
            for row in self._conn.execute(
                "SELECT id FROM projects WHERE worker_id = ?", (worker_id,)
            )
        ]
        self._conn.execute(
            "UPDATE projects SET worker_id = NULL, worker_team_open = 0 WHERE worker_id = ?",
            (worker_id,),
        )
        self._conn.commit()
        return [str(i) for i in ids]

    def update_worktree_per_goal(self, project_id: str, on: bool) -> Project:
        """Turn on or off a worktree and branch per goal. Applies to the next goal."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute(
            "UPDATE projects SET worktree_per_goal = ? WHERE id = ?", (int(on), project_id)
        )
        self._conn.commit()
        return self.get(project_id)

    def update_continue_after_reset(self, project_id: str, on: bool) -> Project:
        """Whether Autopilot continues this project's builder after a usage limit resets."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute(
            "UPDATE projects SET continue_after_reset = ? WHERE id = ?", (int(on), project_id)
        )
        self._conn.commit()
        return self.get(project_id)

    def update_worktree_share(
        self, project_id: str, dirs: Sequence[str], files: Sequence[str]
    ) -> Project:
        """Replace what each goal's worktree links and copies. The caller has already validated the
        paths (``fleet.worktreeshare``); an empty pair clears the setting."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        value = json.dumps({"dirs": list(dirs), "files": list(files)}) if dirs or files else None
        self._conn.execute(
            "UPDATE projects SET worktree_share_json = ? WHERE id = ?", (value, project_id)
        )
        self._conn.commit()
        return self.get(project_id)

    def update_tags(self, project_id: str, tags: Sequence[str]) -> Project:
        """Replace the project's tags (see :func:`normalise_tags`)."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute(
            "UPDATE projects SET tags_json = ? WHERE id = ?",
            (json.dumps(normalise_tags(tags)), project_id),
        )
        self._conn.commit()
        return self.get(project_id)

    def update_delegate_approvals(self, project_id: str, value: bool | None) -> Project:
        """Set the project's own delegated-approvals choice; ``None`` follows the daemon's."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute(
            "UPDATE projects SET delegate_approvals = ? WHERE id = ?",
            (None if value is None else int(value), project_id),
        )
        self._conn.commit()
        return self.get(project_id)

    def update_manager_allowed(self, project_id: str, allowed: bool) -> Project:
        """Let the manager credential act on this project, or not (CUT-255)."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute(
            "UPDATE projects SET manager_allowed = ? WHERE id = ?", (int(allowed), project_id)
        )
        self._conn.commit()
        return self.get(project_id)

    def update_decision_wait(self, project_id: str, minutes: int | None) -> Project:
        """Set how long a builder's decision waits before its recommended option is taken."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute(
            "UPDATE projects SET decision_wait_minutes = ? WHERE id = ?", (minutes, project_id)
        )
        self._conn.commit()
        return self.get(project_id)

    def update_backend(self, project_id: str, backend: str | None) -> Project:
        """Set the project's own backend. It applies the next time its session starts."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute("UPDATE projects SET backend = ? WHERE id = ?", (backend, project_id))
        self._conn.commit()
        return self.get(project_id)

    def update_terminal_command(self, project_id: str, command: str | None) -> Project:
        """Set (or, with ``None``, clear) the command the tmux agent session runs. It applies
        the next time the session starts."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute(
            "UPDATE projects SET terminal_command = ? WHERE id = ?", (command, project_id)
        )
        self._conn.commit()
        return self.get(project_id)

    def update_budget(
        self, project_id: str, *, max_tokens: int | None, max_cost_usd: float | None
    ) -> Project:
        """Set (or clear, with `None`) this project's own run-scoped usage ceiling
        (KAN-1712/ADR-0017) -- the same "reviewed once, not retyped per start call"
        precedent `update_allow` already holds to."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute(
            "UPDATE projects SET max_tokens = ?, max_cost_usd = ? WHERE id = ?",
            (max_tokens, max_cost_usd, project_id),
        )
        self._conn.commit()
        return self.get(project_id)

    def record_team_started(
        self,
        project_id: str,
        team_id: str,
        roles: Sequence[PersistedRole] = (),
        *,
        require_approval: bool = False,
    ) -> None:
        """`roles` defaults to `()` for a caller with nothing to persist (e.g. a
        plain CLI-driven team, which has no daemon restart to survive) — a project
        started that way just isn't resumable later (`FleetDaemon.resume_pending`
        skips any project with no persisted `last_team_roles`, ADR-0010).
        `require_approval` (KAN-1711) persists team-wide, the same resume-fidelity
        reason `roles` does."""
        self.get(project_id)  # raises ProjectNotFoundError if unknown
        self._conn.execute(
            "UPDATE projects SET last_team_id = ?, last_team_roles_json = ?, "
            "last_team_require_approval = ? WHERE id = ?",
            (team_id, _encode_persisted_roles(tuple(roles)), int(require_approval), project_id),
        )
        self._conn.commit()

    def deregister(self, project_id: str) -> bool:
        """Remove `project_id`'s registry row. Returns whether anything was actually
        deleted (mirroring `SecretsStore.delete`'s own return-what-happened shape).
        Never touches `root` or its own `.cuttlefish/` contents — the same
        non-destructive posture `cuttlefish secrets delete` already holds for one
        name, extended to a whole project entry."""
        cursor = self._conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        self._conn.commit()
        return cursor.rowcount > 0
