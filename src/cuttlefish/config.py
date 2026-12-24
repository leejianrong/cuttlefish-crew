"""Config resolution shared by every caller that starts a delegation (ADR-0009).

Originally `cuttlefish.cli`'s own private `_prepare_run`/`_PreparedRun` (factored out
once `run` and `run-team` both needed it, ADR-0007's own comment on why). Pulled out
to its own module now that a second kind of caller exists: the fleet daemon
(`cuttlefish.fleet`) resolves a `Runtime` for each project it starts a team for, the
identical resolution `cuttlefish run`/`run-team` already do, just rooted at that
project's own `root` instead of `Path.cwd()`.

``base_dir`` is where this call's ``.cuttlefish/`` lives — ``Path.cwd()`` for a
``cuttlefish run``/``run-team`` invocation (unchanged), a project's own ``root`` for
the fleet daemon (ADR-0009): every store this project has built (`secrets.db`,
`episodic.db`) stays colocated with the project being worked on, whichever caller is
asking.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from cuttlefish import runtime
from cuttlefish.agents.backend import AgentBackend
from cuttlefish.episodic.store import EpisodicStore
from cuttlefish.sandbox.provider import SandboxProvider
from cuttlefish.secrets.store import (
    SECRETS_KEY_ENV,
    InvalidSecretsKeyError,
    LayeredSecrets,
    SecretsResolver,
    SecretsStore,
)

_LOG = logging.getLogger(__name__)

KOPICODE_BIN_ENV = "CUTTLEFISH_KOPICODE_BIN"
DEFAULT_KOPICODE_BIN = "kopicode"
CLAUDE_CODE_BIN_ENV = "CUTTLEFISH_CLAUDE_CODE_BIN"
DEFAULT_CLAUDE_CODE_BIN = "claude"
CODEX_BIN_ENV = "CUTTLEFISH_CODEX_BIN"
DEFAULT_CODEX_BIN = "codex"
#: The command that starts an ACP agent (CUT-260, ADR-0055): its own ACP entry point and arguments,
#: split like a shell would. Unset, the ``acp`` backend cannot be used.
ACP_AGENT_ENV = "CUTTLEFISH_ACP_AGENT"
#: A JSON object that gives one project, or one of its roles, its own ACP agent command (CUT-266):
#: ``{"my-project": "agent-a --acp", "my-project/reviewer": "agent-b --acp"}``. A key is a project's
#: name or id, then ``/<role>`` for a role. Kept in the operator's environment, not in a project
#: folder, because an agent that could write the command could run anything.
ACP_AGENTS_ENV = "CUTTLEFISH_ACP_AGENTS"
AGENT_BACKEND_ENV = "CUTTLEFISH_AGENT_BACKEND"
DEFAULT_AGENT_BACKEND = "kopicode"
SANDBOX_ENV = "CUTTLEFISH_SANDBOX"
DEFAULT_SANDBOX = "none"


class ConfigError(Exception):
    """A startup configuration problem, checked before a task is accepted (Q17)."""


def resolve_kopicode_binary() -> str:
    return os.environ.get(KOPICODE_BIN_ENV, DEFAULT_KOPICODE_BIN)


def resolve_claude_code_binary() -> str:
    return os.environ.get(CLAUDE_CODE_BIN_ENV, DEFAULT_CLAUDE_CODE_BIN)


def resolve_codex_binary() -> str:
    return os.environ.get(CODEX_BIN_ENV, DEFAULT_CODEX_BIN)


#: How long a person has to answer a Needs-you request, in seconds (ADR-0028).
REQUEST_WINDOW_ENV = "CUTTLEFISH_REQUEST_WINDOW"
DEFAULT_REQUEST_WINDOW_S = 600.0


def resolve_request_window() -> float:
    """``CUTTLEFISH_REQUEST_WINDOW`` seconds (10 s to 24 h), default 10 minutes. The kopicode
    binary may allow less (see ``serve_supports_consent_timeout``)."""
    raw = os.environ.get(REQUEST_WINDOW_ENV)
    if raw is None:
        return DEFAULT_REQUEST_WINDOW_S
    try:
        seconds = float(raw)
    except ValueError:
        seconds = -1.0
    if not 10.0 <= seconds <= 86400.0:
        raise ConfigError(f"{REQUEST_WINDOW_ENV}={raw!r} must be a number of seconds, 10 to 86400")
    return seconds


#: Wake the manager agent when a permission request is raised, so it can answer (ADR-0053).
DELEGATE_APPROVALS_ENV = "CUTTLEFISH_DELEGATE_APPROVALS"


def delegate_approvals() -> bool:
    return os.environ.get(DELEGATE_APPROVALS_ENV, "").lower() in ("1", "true", "yes", "on")


MANAGER_DAILY_TOKENS_ENV = "CUTTLEFISH_MANAGER_DAILY_TOKENS"
MANAGER_DAILY_TURNS_ENV = "CUTTLEFISH_MANAGER_DAILY_TURNS"


def manager_daily_budget() -> tuple[int | None, int | None]:
    """The manager's daily ceiling as ``(tokens, turns)``, each ``None`` when unset (CUT-151).
    Claude Code reports tokens and requests, never dollars, so there is no cost ceiling."""
    out: list[int | None] = []
    for name in (MANAGER_DAILY_TOKENS_ENV, MANAGER_DAILY_TURNS_ENV):
        raw = os.environ.get(name, "").strip()
        if not raw:
            out.append(None)
            continue
        if not raw.isdigit() or int(raw) < 1:
            raise ConfigError(f"{name}={raw!r} must be a whole number above zero")
        out.append(int(raw))
    return out[0], out[1]


def manager_clear_context() -> bool:
    """``CUTTLEFISH_MANAGER_CLEAR_CONTEXT=1``: type ``/clear`` into the idle manager session
    before a wake (CUT-273, ADR-0055). Opt-in: it only pays once the context is long."""
    return os.environ.get("CUTTLEFISH_MANAGER_CLEAR_CONTEXT", "").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def resolve_acp_command() -> tuple[str, ...]:
    """The ACP agent's command line from ``CUTTLEFISH_ACP_AGENT``, or ``()`` when unset."""
    raw = os.environ.get(ACP_AGENT_ENV, "").strip()
    try:
        return tuple(shlex.split(raw))
    except ValueError as exc:
        raise ConfigError(f"{ACP_AGENT_ENV} is not a valid command line: {exc}") from exc


def resolve_acp_commands(project_keys: Sequence[str]) -> dict[str, tuple[str, ...]]:
    """The commands ``CUTTLEFISH_ACP_AGENTS`` gives this project, by role (``""`` is the whole
    project). ``project_keys`` are the names it may be listed under (its name and its id)."""
    raw = os.environ.get(ACP_AGENTS_ENV, "").strip()
    if not raw:
        return {}
    try:
        table = json.loads(raw)
    except ValueError as exc:
        raise ConfigError(f"{ACP_AGENTS_ENV} is not valid JSON: {exc}") from exc
    if not isinstance(table, dict) or not all(isinstance(v, str) for v in table.values()):
        raise ConfigError(f'{ACP_AGENTS_ENV} must be an object of "project[/role]": "command"')
    found: dict[str, tuple[str, ...]] = {}
    for key, line in table.items():
        for name in project_keys:
            if key == name or key.startswith(f"{name}/"):
                try:
                    command = tuple(shlex.split(line))
                except ValueError as exc:
                    raise ConfigError(
                        f"{ACP_AGENTS_ENV}[{key!r}] is not a command line: {exc}"
                    ) from exc
                if not command:
                    raise ConfigError(f"{ACP_AGENTS_ENV}[{key!r}] is empty")
                found[key[len(name) + 1 :]] = command
    return found


def validate_backend_name(choice: str, *, source: str) -> str:
    if choice not in ("kopicode", "claude-code", "codex", "acp"):
        raise ConfigError(
            f"unknown {source}={choice!r}; expected 'kopicode', 'claude-code', 'codex', or 'acp'"
        )
    return choice


def resolve_agent_backend(override: str | None = None) -> str:
    """Which :class:`~cuttlefish.agents.backend.AgentBackend` a delegation runs
    through (ADR-0005) — "kopicode" by default, matching V1/V2's only backend.

    ``override`` (KAN-1809) is a project's own backend; it wins over the
    process-wide ``CUTTLEFISH_AGENT_BACKEND``, which stays the default for anything
    that names none.
    """
    if override is not None:
        return validate_backend_name(override, source="backend")
    return validate_backend_name(
        os.environ.get(AGENT_BACKEND_ENV, DEFAULT_AGENT_BACKEND), source=AGENT_BACKEND_ENV
    )


def check_binary_on_path(binary: str, *, env_hint: str) -> None:
    """Fail closed, before a task is even accepted (Q17) — not discovered mid-task."""
    if shutil.which(binary) is None:
        raise ConfigError(f"{binary!r} is not on PATH. Install it, or set {env_hint} to its path.")


def resolve_sandbox_provider() -> SandboxProvider | None:
    """Real containment for the kopicode delegation (docs/SLICES.md V2 step 2,
    KAN-1010) — opt-in, not the default. "none" (unset) keeps V1's original
    behaviour: the delegation runs directly against ``root``, the named exception
    ADR-0002's addendum already accepts, not silently widened just because a
    sandbox package now exists.
    """
    choice = os.environ.get(SANDBOX_ENV, DEFAULT_SANDBOX)
    if choice == "none":
        return None
    if choice == "container":
        from cuttlefish.sandbox.container import ContainerSandboxProvider, DockerNotAvailableError

        try:
            return ContainerSandboxProvider()
        except DockerNotAvailableError as exc:
            raise ConfigError(str(exc)) from exc
    if choice == "e2b":
        try:
            from cuttlefish.sandbox.e2b import E2bSandboxProvider, MissingApiKeyError
        except ImportError as exc:
            raise ConfigError(
                f"{SANDBOX_ENV}=e2b needs the e2b extra: uv sync --extra e2b "
                "(or pip install 'cuttlefish[e2b]')"
            ) from exc
        try:
            return E2bSandboxProvider()
        except MissingApiKeyError as exc:
            raise ConfigError(str(exc)) from exc
    raise ConfigError(f"unknown {SANDBOX_ENV}={choice!r}; expected 'none', 'container', or 'e2b'")


def secrets_db_path(base_dir: Path) -> Path:
    return base_dir / ".cuttlefish" / "secrets.db"


def resolve_secrets_store(
    base_dir: Path, *, central_db: Path | None = None
) -> SecretsResolver | None:
    """Project-scoped secrets (ADR-0006) — opt-in, mirroring
    :func:`resolve_sandbox_provider`'s "none by default" posture. An operator who
    never sets ``CUTTLEFISH_SECRETS_KEY`` gets today's exact V1/V2 behaviour: no
    store, every credential still resolved from ``os.environ`` by each backend's own
    ``_credential_envs``.

    With ``central_db`` (the fleet daemon) the central store is read first and the project
    folder's own ``secrets.db`` after it, only when one is already there: a daemon start does
    not leave an empty one behind.
    """
    if SECRETS_KEY_ENV not in os.environ:
        return None
    try:
        if central_db is None:
            return SecretsStore.open(secrets_db_path(base_dir))
        central = SecretsStore.open(central_db)
        folder = secrets_db_path(base_dir)
        if not folder.exists():
            return central
        try:
            return LayeredSecrets(central, SecretsStore.open(folder))
        except InvalidSecretsKeyError:
            central.close()
            raise
    except InvalidSecretsKeyError as exc:
        raise ConfigError(str(exc)) from exc


def resolve_project_secrets(
    *,
    backend: AgentBackend,
    secrets_store: SecretsResolver | None,
    project: str,
    secret_names: list[str],
) -> dict[str, str]:
    """Every name this delegation should try to resolve from `secrets_store` --
    an operator's own `--secret` declarations plus whatever `backend` always tries
    ambiently (`AgentBackend.CREDENTIAL_ENV_VARS`, ADR-0006) -- resolved eagerly here
    (not just inside the task) so a missing *declared* name fails closed before a
    task is even accepted (Q17), and so the same resolved values can seed the
    episodic journal's redactor.
    """
    if secrets_store is None:
        if secret_names:
            raise ConfigError(f"--secret was given but {SECRETS_KEY_ENV} is not set")
        return {}
    names = sorted(set(secret_names) | set(backend.CREDENTIAL_ENV_VARS))
    resolved = secrets_store.resolve(project, names)
    missing = [name for name in secret_names if name not in resolved]
    if missing:
        raise ConfigError(
            f"declared secret(s) not found for project {project!r} or the shared scope: "
            + ", ".join(missing)
        )
    return resolved


@dataclass(frozen=True, slots=True)
class PreparedRun:
    """Every config seam a delegation resolves identically before starting its own
    workflow — shared by `cuttlefish.cli`'s `run`/`run-team` and `cuttlefish.fleet`
    (ADR-0007's own factoring, extended by ADR-0009 past a single CLI process)."""

    kopicode_binary: str
    claude_code_binary: str
    codex_binary: str
    agent_backend: str
    sandbox_provider: SandboxProvider | None
    secrets_store: SecretsResolver | None
    episodic_store: EpisodicStore
    #: The names this run declared; the fleet daemon's are every secret the project can use.
    secret_names: tuple[str, ...] = ()
    #: The ACP agent's command line (``CUTTLEFISH_ACP_AGENT``); empty when unset.
    acp_command: tuple[str, ...] = ()
    #: This project's own ACP commands by role, ``""`` for the whole project (CUT-266).
    acp_commands: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def close(self) -> None:
        self.episodic_store.close()
        if self.secrets_store is not None:
            self.secrets_store.close()

    def as_runtime(self) -> runtime.Runtime:
        return runtime.Runtime(
            episodic_store=self.episodic_store,
            kopicode_binary=self.kopicode_binary,
            claude_code_binary=self.claude_code_binary,
            codex_binary=self.codex_binary,
            acp_command=self.acp_command,
            acp_commands=self.acp_commands,
            agent_backend=self.agent_backend,
            sandbox_provider=self.sandbox_provider,
            secrets_store=self.secrets_store,
            secret_names=self.secret_names,
        )


def prepare_run(
    *,
    project: str,
    secret_names: list[str],
    base_dir: Path | None = None,
    agent_backend: str | None = None,
    extra_backends: Sequence[str] = (),
    central_secrets_db: Path | None = None,
    project_keys: Sequence[str] = (),
) -> PreparedRun:
    """Resolve the backend, LLM provider, sandbox, and secrets store for one
    delegation rooted at `base_dir` (default: `Path.cwd()`) -- or raise
    `ConfigError`, closing any secrets store already opened first, so a caller only
    has to report the error, no further cleanup required.

    Building the episodic store's redactor (which needs these same resolved secret
    names, Q39) is the caller's job, not this function's -- `cuttlefish.cli`'s
    `_prepare_run` and `cuttlefish.fleet`'s runtime factory each open their own
    `EpisodicStore` with their own redaction lookup, both rooted at the same
    `base_dir` this function resolved against.
    """
    resolved_base_dir = base_dir if base_dir is not None else Path.cwd()
    kopicode_binary = resolve_kopicode_binary()
    claude_code_binary = resolve_claude_code_binary()
    codex_binary = resolve_codex_binary()
    acp_command = resolve_acp_command()
    acp_commands = resolve_acp_commands(project_keys)

    from cuttlefish.agents.registry import resolve_backend

    secrets_store = None
    try:
        agent_backend = resolve_agent_backend(agent_backend)
        # Every backend any role may name is checked now (Q17), not mid-task.
        for needed in dict.fromkeys([agent_backend, *extra_backends]):
            validate_backend_name(needed, source="backend")
            if needed == "kopicode":
                check_binary_on_path(kopicode_binary, env_hint=KOPICODE_BIN_ENV)
            elif needed == "claude-code":
                check_binary_on_path(claude_code_binary, env_hint=CLAUDE_CODE_BIN_ENV)
            elif needed == "acp":
                if not acp_command and not acp_commands:
                    raise ConfigError(
                        f"the acp backend needs {ACP_AGENT_ENV}: the command that starts "
                        "your ACP agent, for example 'my-agent --acp'"
                    )
                for command in dict.fromkeys(
                    [*([acp_command] if acp_command else []), *acp_commands.values()]
                ):
                    check_binary_on_path(command[0], env_hint=ACP_AGENTS_ENV)
            else:
                check_binary_on_path(codex_binary, env_hint=CODEX_BIN_ENV)
        _LOG.info(
            "backend=%s binaries: kopicode=%s claude=%s codex=%s",
            agent_backend,
            shutil.which(kopicode_binary) or "-",
            shutil.which(claude_code_binary) or "-",
            shutil.which(codex_binary) or "-",
        )
        backend = resolve_backend(
            agent_backend,
            kopicode_binary=kopicode_binary,
            claude_code_binary=claude_code_binary,
            codex_binary=codex_binary,
            acp_command=acp_commands.get("")
            or acp_command
            or next(iter(acp_commands.values()), ()),
        )
        secrets_store = resolve_secrets_store(resolved_base_dir, central_db=central_secrets_db)
        sandbox_provider = resolve_sandbox_provider()
        resolved_secrets = resolve_project_secrets(
            backend=backend,
            secrets_store=secrets_store,
            project=project,
            secret_names=secret_names,
        )
    except ConfigError:
        if secrets_store is not None:
            secrets_store.close()
        raise

    from cuttlefish.episodic.redact import DEFAULT_SECRET_ENV_VARS, Redactor

    def _redaction_lookup(name: str) -> str | None:
        return resolved_secrets.get(name) or os.environ.get(name)

    # Every secret this run can hand an agent is scrubbed from the journal, not only the
    # backend's own credential: a project secret's value must never be written either.
    redaction_names = sorted(
        set(DEFAULT_SECRET_ENV_VARS) | set(backend.CREDENTIAL_ENV_VARS) | set(resolved_secrets)
    )
    episodic_store = EpisodicStore.open(
        resolved_base_dir / ".cuttlefish" / "episodic.db",
        redactor=Redactor(redaction_names, lookup=_redaction_lookup),
    )
    return PreparedRun(
        kopicode_binary=kopicode_binary,
        claude_code_binary=claude_code_binary,
        codex_binary=codex_binary,
        acp_command=acp_command,
        acp_commands=acp_commands,
        agent_backend=agent_backend,
        sandbox_provider=sandbox_provider,
        secrets_store=secrets_store,
        episodic_store=episodic_store,
        secret_names=tuple(secret_names),
    )
