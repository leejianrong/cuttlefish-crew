"""The coding-agent delegation, wrapped as a satay task (ADR-0001, ADR-0005).

``side_effect=True``: invoking a coding-agent backend genuinely has real-world
effects (it can edit files, and run shell commands once a policy allows it,
ADR-0002's addendum), and satay's own execution guarantees exist precisely to
make a retried side-effecting call safe rather than repeated — see
``cuttlefish.episodic.store``'s module docstring for the one race this
doesn't close.

Which backend actually runs a given call, and whether it runs inside a
sandbox, are both resolved from the process-wide ``runtime.Runtime``
(``cuttlefish.runtime``) at call time, not baked into this task's own
identity. Everything backend-specific — its own policy mechanics, its own
sandbox mounts and credential forwarding — lives on the
:class:`~cuttlefish.agents.backend.AgentBackend` itself
(``cuttlefish.agents``), not here. This replaces V1/V2's kopicode-hardcoded
``delegate_to_kopicode`` (ADR-0005).

``project``/``secret_names`` (ADR-0006) resolve into an actual secrets
mapping *inside* this call, never before or after it: ``secret_names`` (a
list of names) is a safe satay task argument, durably journaled like any
other, but the *values* those names resolve to are not — they're a local
variable here, handed straight to ``backend.delegate()`` and never returned
from this task or passed as another task's argument. See ADR-0006 for why
that boundary matters (satay's own journal has no redaction for a value it
was never told to look for).
"""

from __future__ import annotations

import logging
import os
from typing import Any

import satay

from cuttlefish import present, runtime
from cuttlefish.agents.outcome import DelegationOutcome
from cuttlefish.agents.registry import resolve_backend
from cuttlefish.artifacts import AGENT_NOTE
from cuttlefish.broker import BrokerRoute, Lease
from cuttlefish.delegate import conversations
from cuttlefish.delegate.presets import read_only_allow, resolve_allow
from cuttlefish.permissions import READ_ONLY
from cuttlefish.secrets.files import FILE_SUFFIX, materialized
from cuttlefish.secrets.store import DEFAULT_PROJECT

_LOG = logging.getLogger(__name__)


@satay.task(side_effect=True)
async def delegate_to_agent_backend(
    task_text: str,
    root: str,
    allow: list[list[str]] | None = None,
    project: str = DEFAULT_PROJECT,
    secret_names: list[str] | None = None,
    agent_backend: str | None = None,
    access: str | None = None,
    presets: list[str] | None = None,
    limits: dict[str, int] | None = None,
    workdir: str | None = None,
    secret_grants: list[str] | None = None,
) -> DelegationOutcome:
    """``agent_backend`` (KAN-1809) is a per-call override of the runtime's default;
    callers pass it only when set, so a call that names none has the identical
    recorded arguments it always had (replay-safe for an in-flight run).

    ``allow`` is what the operator *declared*; the built-in presets are added here, inside
    the side-effecting task, so the recorded arguments stay the raw declaration (V4-A).

    ``access`` (V4-B/V4-C, ADR-0024/0025) is the effective permission level, passed only when
    it is not ``standard`` so every other call's recorded arguments are unchanged:
    ``read-only`` is inspection-only commands, ``ask-first`` is no command at all,
    ``auto`` is the presets for backends that need a list (the backend widens it itself).
    ``auto`` and ``read-only`` also reach the backend as ``mode``.

    ``presets`` (V4-F) is the project's chosen command groups, passed only when it differs from
    the defaults, for the same replay reason.

    ``limits`` (ADR-0030) is the role's own turn, token, context and time settings, passed only
    when it sets any; only kopicode takes them (the others have no such controls).

    ``secret_grants`` (CUT-326) is the secret names this role may use, passed only when its role
    limits them; the names are not secret, so they ride the task arguments.

    ``workdir`` (CUT-239, ADR-0054) is the folder the agent runs in when a team gave this role its
    own git worktree, inside ``root`` and passed only then. ``root`` stays the project root for the
    journal and handover; the conversation registry maps a worktree back to it
    (``conversations.project_root``), and the agent's own never-allowed check holds the role to
    its worktree, which is inside the project root."""
    runtime_ = runtime.current()
    # The role this round belongs to: only the daemon knows it (`requests`), so a one-shot run has
    # the project's own ACP command at most (CUT-266).
    role = runtime_.requests.role_for(task_text) if runtime_.requests else None
    backend = resolve_backend(
        agent_backend or runtime_.agent_backend,
        kopicode_binary=runtime_.kopicode_binary,
        claude_code_binary=runtime_.claude_code_binary,
        codex_binary=runtime_.codex_binary,
        acp_command=(
            (runtime_.acp_commands.get(role) if role else None)
            or runtime_.acp_commands.get("")
            or runtime_.acp_command
        ),
    )
    names = sorted(
        set(secret_names or []) | set(backend.CREDENTIAL_ENV_VARS) | set(runtime_.secret_names)
    )
    if secret_grants is not None:
        # Least privilege (CUT-326): a role resolves only what it was granted, plus its backend's
        # own model key, so another name's value is never even decrypted for it.
        names = [n for n in names if n in secret_grants or n in backend.CREDENTIAL_ENV_VARS]
    secrets_store = runtime_.secrets_store
    resolved_secrets = secrets_store.resolve(project, names) if secrets_store is not None else {}
    if access == READ_ONLY:
        effective_allow = read_only_allow()
    elif access == "ask-first":
        effective_allow = []
    else:
        effective_allow = resolve_allow(allow, presets)
    mode_kwargs: dict[str, Any] = {"mode": access} if access in ("auto", READ_ONLY) else {}
    # A person can be asked (ADR-0028) only inside the fleet daemon, only of a backend that can
    # hold a request open (kopicode; Codex over app-server, V4-M; Claude Code over stream-json,
    # V4-K), and never for Auto or a read-only role. It rides the runtime, not the task
    # arguments, so recorded calls and replay are unchanged.
    requests = runtime_.requests
    if (
        requests is not None
        and backend.NAME in ("kopicode", "codex", "claude-code", "acp")
        and access not in ("auto", READ_ONLY)
    ):
        mode_kwargs["asker"] = requests.asker(
            role=requests.role_for(task_text), backend=backend.NAME
        )
    backend_name = getattr(backend, "NAME", None)
    if backend_name in ("codex", "claude-code", "kopicode", "acp"):
        # CUT-92, CUT-93, CUT-94: the role this round belongs to. Not a task argument, so recorded
        # calls and replay are unchanged. `session` (the conversation to continue) only when
        # continuity is on; `live_role` (who can steer the running turn, ADR-0033) only for
        # Codex, inside the daemon.
        if conversations.resume_enabled(backend_name):
            mode_kwargs["session"] = role
        if backend_name == "codex" and role:
            mode_kwargs["live_role"] = role
        if backend_name == "codex" and requests is not None:
            # CUT-102: Codex reports usage after every model call; journal it while the turn runs.
            mode_kwargs["usage_sink"] = requests.usage_sink(role)
    if limits and backend.NAME in ("kopicode", "codex", "claude-code"):
        mode_kwargs["limits"] = limits
    # ADR-0031: when the daemon runs a broker, the agent is leased its model key instead of
    # holding it. The lease is closed with the round, whatever the round does.
    lease: Lease | None = None
    route: BrokerRoute | None = getattr(backend, "BROKER_ROUTE", None)
    if runtime_.broker is not None and runtime_.sandbox_provider is None and route is not None:
        ambient = os.environ if route.ambient else {}
        key = resolved_secrets.get(route.key_env) or ambient.get(route.key_env)
        if key:
            lease = runtime_.broker.lease(
                route.upstream,
                key,
                base=resolved_secrets.get(route.base_env) or ambient.get(route.base_env),
                project=requests.project_id if requests is not None else project,
            )
            resolved_secrets = {k: v for k, v in resolved_secrets.items() if k != route.key_env}
            mode_kwargs["lease"] = lease
    present.install(workdir or root)  # ADR-0056: the file AGENT_NOTE points at
    if runtime_.sandbox_provider is not None and any(
        name.endswith(FILE_SUFFIX) for name in resolved_secrets
    ):
        # A path on this machine means nothing inside a sandbox, so fail closed (CUT-324).
        raise ValueError(f"a {FILE_SUFFIX} secret cannot be delivered to a sandboxed agent")
    try:
        with materialized(resolved_secrets) as agent_secrets:
            outcome = await backend.delegate(
                task_text=f"{AGENT_NOTE}\n\n{task_text}",
                root=workdir or root,
                allow=effective_allow,
                secrets=agent_secrets,
                sandbox_provider=runtime_.sandbox_provider,
                **mode_kwargs,
            )
    finally:
        if lease is not None and runtime_.broker is not None:
            runtime_.broker.revoke(lease)
    if (
        requests is not None
        and outcome.kind == "failed"
        and outcome.failure_kind == "environment_stuck"
        and not requests.broker.is_closed(requests.team_id)
    ):
        # ADR-0029: say what is wrong where a person looks. No answer is held for; the round
        # is over, and the card ends when the role is steered or the team ends.
        requests.broker.raise_blocked(
            project_id=requests.project_id,
            team_id=requests.team_id,
            role=requests.role_for(task_text),
            backend=backend.NAME,
            title="{who} is stuck on the project's environment",
            detail=outcome.detail or outcome.reason or "",
            why=(
                "Its shell commands kept failing because a tool or package is missing, so it "
                "was stopped before it used all its turns. Fix the environment, then steer it."
            ),
        )
    return outcome


@satay.task(side_effect=True)
async def raise_no_progress_card(
    team_id: str, role: str, backend: str, rounds: int, refused: str | None = None
) -> bool:
    """Say, where a person looks, that a role was held because several rounds changed nothing
    (ADR-0030). A durable task, not a call in the workflow body: a workflow is replayed, and a
    card raised there would be raised again on every replay. Nothing waits on the card: it ends
    when the role is steered or the team ends. ``False`` when there is no inbox to put it in.

    ``refused`` is what the last round was refused (``'sudo x' (never_allowed:...)``) when the
    rounds ended on a refusal, not on running out of room: the card then says what was refused,
    not that the agent went round in circles."""
    requests = runtime.current().requests
    if requests is None or requests.broker.is_closed(team_id):
        return False
    if refused is not None:
        requests.broker.raise_blocked(
            project_id=requests.project_id,
            team_id=team_id,
            role=role,
            backend=backend,
            title="{who} keeps being refused",
            detail=f"{rounds} rounds in a row ended on a refused command and changed no file. "
            f"Refused: {refused}",
            why=(
                "The mode or the blocked list said no each time. Change the project's mode or "
                "command list if the command is fine, or steer it to do the work another way."
            ),
        )
        _LOG.warning(
            "role %s held after %d rounds in a row that were refused: %s", role, rounds, refused
        )
        return True
    requests.broker.raise_blocked(
        project_id=requests.project_id,
        team_id=team_id,
        role=role,
        backend=backend,
        title="{who} has gone round in circles",
        detail=f"{rounds} rounds in a row used all their room and changed no file.",
        why=(
            "It was stopped before it spent more. Look at what it is stuck on, then steer it "
            "to give it another round."
        ),
    )
    _LOG.warning("role %s held after %d rounds in a row that changed no file", role, rounds)
    return True
