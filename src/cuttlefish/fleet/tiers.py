"""What each paired device may do, per route (ADR-0037, ADR-0039).

A device reaching the daemon through the relay has a tier. The PC's own dashboard (the loopback
token or the password session) is the owner and is not limited by tiers. A tier includes every
lower one.

`ROUTE_TIERS` names the tier every route needs. A route that is not listed needs ADMIN, so
adding a route and forgetting it fails closed, and `tests/unit/fleet/test_tiers.py` fails too,
listing it."""

from __future__ import annotations

import re
from enum import IntEnum


class Tier(IntEnum):
    #: A worker machine (ADR-0057), below View: it reaches only the routes listed at this tier, and
    #: no person's device may reach those. Never a choice for a device.
    WORKER = 0
    VIEW = 1
    APPROVE = 2
    TERMINAL = 3
    ADMIN = 4

    @property
    def label(self) -> str:
        return self.name.lower()


#: What a new device gets (ADR-0037, decided by Jian 2026-10-17).
DEFAULT_TIER = Tier.APPROVE


def parse_tier(name: str) -> Tier:
    tier = Tier.__members__.get(name.upper())
    if tier is None or tier is Tier.WORKER:
        raise ValueError(f"unknown tier {name!r}; one of view, approve, terminal, admin")
    return tier


#: Routes that need no credential at all, so no tier either.
PUBLIC = None

#: `(method, path template)` to the tier it needs. `WS` is a websocket.
ROUTE_TIERS: dict[tuple[str, str], Tier | None] = {
    ("GET", "/api/auth-mode"): PUBLIC,
    ("POST", "/api/login"): PUBLIC,
    # A session's hook script, with a token of its own that opens only this route (ADR-0040).
    ("POST", "/api/hooks/claude-code/{project_id}"): PUBLIC,
    # A worker machine's own routes (ADR-0057): the only ones it may reach.
    ("POST", "/api/worker/heartbeat"): Tier.WORKER,
    ("POST", "/api/worker/work"): Tier.WORKER,  # what to start or stop on this machine
    ("POST", "/api/worker/teams/{team_id}/events"): Tier.WORKER,  # its own team's journal only
    ("POST", "/api/worker/teams/{team_id}/finish"): Tier.WORKER,
    (
        "POST",
        "/api/worker/sync",
    ): Tier.WORKER,  # the skills and files it should hold; never a secret
    ("POST", "/api/worker/stack"): Tier.WORKER,  # how its compose stack order went
    ("POST", "/api/worker/stack/pages/{request_id}"): Tier.WORKER,  # a page it fetched for a person
    # Read.
    ("GET", "/api/limits"): Tier.VIEW,
    ("GET", "/api/permissions"): Tier.VIEW,
    ("GET", "/api/roles"): Tier.VIEW,
    ("GET", "/api/projects/{project_id}/stack"): Tier.VIEW,
    ("GET", "/api/templates"): Tier.VIEW,
    ("GET", "/api/projects"): Tier.VIEW,
    ("GET", "/api/projects/{project_id}"): Tier.VIEW,
    ("GET", "/api/projects/{project_id}/agent-session"): Tier.VIEW,
    ("GET", "/api/projects/{project_id}/goal"): Tier.VIEW,
    # The goal's changed code, bounded, with secret-looking and ignored files left out. View, not
    # more: it only reads, and the journal (also View) already carries what the agent wrote and ran.
    ("GET", "/api/projects/{project_id}/goal/diff"): Tier.VIEW,
    ("GET", "/api/projects/{project_id}/goal/diff/stat"): Tier.VIEW,  # counts only
    # The goal's PR state and check names, read-only through the machine's gh (cached); the PR's
    # address is already in the goal at View, and nothing here changes or merges anything.
    ("GET", "/api/projects/{project_id}/goal/pull-request"): Tier.VIEW,
    ("GET", "/api/projects/{project_id}/overview"): Tier.VIEW,
    ("GET", "/api/projects/{project_id}/digest"): Tier.VIEW,
    ("GET", "/api/projects/{project_id}/autopilot"): Tier.VIEW,
    ("GET", "/api/projects/{project_id}/artifacts"): Tier.VIEW,
    ("GET", "/api/projects/{project_id}/artifacts/file"): Tier.VIEW,
    ("GET", "/api/projects/{project_id}/environment"): Tier.VIEW,
    ("GET", "/api/projects/{project_id}/events"): Tier.VIEW,
    ("GET", "/api/projects/{project_id}/requests"): Tier.VIEW,
    ("GET", "/api/requests"): Tier.VIEW,
    ("GET", "/api/relay"): Tier.VIEW,
    # Answer, steer, start and stop.
    # The conversation itself: what the agent was asked and what its tools printed.
    ("GET", "/api/projects/{project_id}/chat"): Tier.APPROVE,
    ("POST", "/api/projects/{project_id}/approve"): Tier.APPROVE,
    ("POST", "/api/projects/{project_id}/requests/{request_id}/answer"): Tier.APPROVE,
    ("POST", "/api/projects/{project_id}/steer"): Tier.APPROVE,
    # Review text from the forge: other people's free text, and sending it on is its only use.
    ("GET", "/api/projects/{project_id}/goal/pull-request/comments"): Tier.APPROVE,
    ("POST", "/api/projects/{project_id}/decisions"): Tier.APPROVE,
    ("POST", "/api/projects/{project_id}/start"): Tier.APPROVE,
    ("POST", "/api/projects/{project_id}/stop"): Tier.APPROVE,
    (
        "POST",
        "/api/projects/{project_id}/stack/start",
    ): Tier.APPROVE,  # runs its compose file on a worker
    ("POST", "/api/projects/{project_id}/stack/stop"): Tier.APPROVE,
    ("GET", "/api/projects/{project_id}/stack/page"): Tier.APPROVE,  # what its web port serves
    ("POST", "/api/projects/{project_id}/kill"): Tier.APPROVE,  # stop everything here
    ("POST", "/api/kill-all"): Tier.APPROVE,  # stop everything everywhere, from a phone
    ("POST", "/api/projects/{project_id}/goal"): Tier.APPROVE,
    ("POST", "/api/projects/{project_id}/autopilot/{action}"): Tier.APPROVE,
    ("POST", "/api/projects/{project_id}/agent-session/start"): Tier.APPROVE,
    ("POST", "/api/projects/{project_id}/agent-session/stop"): Tier.APPROVE,
    ("GET", "/api/devices"): Tier.APPROVE,
    ("GET", "/api/workers"): Tier.APPROVE,
    ("POST", "/api/usage/refresh"): Tier.APPROVE,  # starts a short-lived codex app-server
    ("GET", "/api/usage"): Tier.VIEW,  # each backend's limit windows on this machine, no secrets
    ("DELETE", "/api/devices/{device_id}"): Tier.APPROVE,  # a lost phone is cut off from another
    # The agent's terminal.
    ("WS", "/api/projects/{project_id}/terminal"): Tier.TERMINAL,
    ("GET", "/api/stepup"): Tier.VIEW,  # how many passkeys, never a key
    ("POST", "/api/stepup/options"): Tier.TERMINAL,
    ("POST", "/api/stepup/assert"): Tier.TERMINAL,
    # Typing into the agent's session from the chat box: the same typed access.
    ("POST", "/api/projects/{project_id}/chat"): Tier.TERMINAL,
    # Settings, secrets, folders, projects and devices.
    ("GET", "/api/fs"): Tier.ADMIN,
    ("GET", "/api/fs/inspect"): Tier.ADMIN,
    ("POST", "/api/projects"): Tier.ADMIN,
    ("DELETE", "/api/projects/{project_id}"): Tier.ADMIN,
    ("PATCH", "/api/projects/{project_id}/allow"): Tier.ADMIN,
    ("PATCH", "/api/projects/{project_id}/budget"): Tier.ADMIN,
    ("PATCH", "/api/projects/{project_id}/environment"): Tier.ADMIN,
    ("PATCH", "/api/projects/{project_id}/decision-wait"): Tier.ADMIN,
    ("PATCH", "/api/projects/{project_id}/delegate-approvals"): Tier.ADMIN,
    ("PATCH", "/api/projects/{project_id}/limits"): Tier.ADMIN,
    ("PATCH", "/api/projects/{project_id}/mode"): Tier.ADMIN,
    ("PATCH", "/api/projects/{project_id}/presets"): Tier.ADMIN,
    ("PATCH", "/api/projects/{project_id}/tags"): Tier.ADMIN,
    ("PATCH", "/api/projects/{project_id}/terminal-command"): Tier.ADMIN,
    (
        "PATCH",
        "/api/projects/{project_id}/continue-after-reset",
    ): Tier.ADMIN,  # who may unattended-resume
    ("PATCH", "/api/projects/{project_id}/worktree-per-goal"): Tier.ADMIN,
    ("PATCH", "/api/projects/{project_id}/worktree-share"): Tier.ADMIN,  # links and copies files
    ("PATCH", "/api/projects/{project_id}/worker"): Tier.ADMIN,  # where its code and secrets go
    ("POST", "/api/projects/{project_id}/move"): Tier.ADMIN,  # stops its team, sends its code on
    ("POST", "/api/projects/{project_id}/goal/worktree/remove"): Tier.ADMIN,  # deletes a folder
    ("POST", "/api/projects/{project_id}/pull-request"): Tier.ADMIN,  # leaves the machine (gh)
    ("PATCH", "/api/projects/{project_id}/roles"): Tier.ADMIN,
    ("GET", "/api/projects/{project_id}/schedules"): Tier.ADMIN,
    ("POST", "/api/projects/{project_id}/schedules"): Tier.ADMIN,  # starts work unattended
    ("PATCH", "/api/schedules/{schedule_id}"): Tier.ADMIN,
    ("DELETE", "/api/schedules/{schedule_id}"): Tier.ADMIN,
    ("GET", "/api/projects/{project_id}/secrets"): Tier.ADMIN,
    ("PUT", "/api/projects/{project_id}/secrets/{name}"): Tier.ADMIN,
    ("DELETE", "/api/projects/{project_id}/secrets/{name}"): Tier.ADMIN,
    ("GET", "/api/projects/{project_id}/secrets/{name}/history"): Tier.ADMIN,  # names and times
    ("POST", "/api/projects/{project_id}/secrets/{name}/rollback"): Tier.ADMIN,
    ("GET", "/api/secrets/audit"): Tier.ADMIN,
    ("GET", "/api/secrets"): Tier.ADMIN,
    ("PUT", "/api/secrets/{name}"): Tier.ADMIN,
    ("DELETE", "/api/secrets/{name}"): Tier.ADMIN,
    ("POST", "/api/workers/pairing"): Tier.ADMIN,
    ("DELETE", "/api/workers/{worker_id}"): Tier.ADMIN,  # closes its channel, revokes its leases
    ("GET", "/api/shells"): Tier.ADMIN,
    ("POST", "/api/secrets/reveal"): Tier.ADMIN,
    ("POST", "/api/shells/{shell_id}/kill"): Tier.ADMIN,
    ("POST", "/api/stepup/register-options"): Tier.ADMIN,
    ("POST", "/api/stepup/register"): Tier.ADMIN,
    ("POST", "/api/devices/pairing"): Tier.ADMIN,
    ("DELETE", "/api/devices/pairing"): Tier.ADMIN,
    ("POST", "/api/devices/pending/{pending_id}/confirm"): Tier.ADMIN,
    ("POST", "/api/devices/pending/{pending_id}/reject"): Tier.ADMIN,
    ("PATCH", "/api/devices/{device_id}"): Tier.ADMIN,
}


def _pattern(template: str) -> re.Pattern[str]:
    return re.compile(
        "^"
        + re.sub(r"\{[^/]+\}", "[^/]+", re.escape(template).replace(r"\{", "{").replace(r"\}", "}"))
        + "$"
    )


# A literal segment must beat a placeholder (`/api/devices/pairing` over
# `/api/devices/{device_id}`), so the most specific template is tried first.
_COMPILED = sorted(
    ((method, template, _pattern(template)) for (method, template) in ROUTE_TIERS),
    key=lambda row: (row[1].count("{"), -len(row[1])),
)


def _route(method: str, path: str) -> tuple[str, str] | None:
    """The `ROUTE_TIERS` key a request matches, most specific template first."""
    for known, template, pattern in _COMPILED:
        if known == method.upper() and pattern.match(path):
            return known, template
    return None


def required_tier(method: str, path: str) -> Tier | None:
    """The tier a request needs, or `None` for a path that is not the API (the dashboard's own
    files). An API route with no entry in the table needs ADMIN."""
    if not path.startswith("/api/"):
        return None
    route = _route(method, path)
    return ROUTE_TIERS[route] if route else Tier.ADMIN


#: The routes the manager credential may reach (ADR-0046, ADR-0050): what its MCP tools call, and
#: nothing more. It is held to APPROVE as well, so every route here must need APPROVE or less (a
#: test checks it); the list narrows it further, because APPROVE alone would let it revoke a
#: paired device or start and stop teams.
MANAGER_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/projects"),
        ("GET", "/api/projects/{project_id}"),
        ("GET", "/api/projects/{project_id}/digest"),
        ("GET", "/api/requests"),
        ("GET", "/api/projects/{project_id}/requests"),
        ("POST", "/api/projects/{project_id}/requests/{request_id}/answer"),
        ("POST", "/api/projects/{project_id}/steer"),
        ("POST", "/api/projects/{project_id}/decisions"),
    }
)


def steer_tier_refusal(caller: tuple[str, str], *, team_running: bool) -> str | None:
    """Why a steer must be refused for this caller, or ``None``. Steering a running team's role is
    Approve, as the route says. With no team running a steer is typed into the builder's session,
    which is what the Terminal tier is for (CUT-303), so a device below it is refused. The owner
    (the daemon's own token) and the manager credential are not devices: the manager's message to
    a builder is its designed way to nudge a stalled one (ADR-0046), and it has no terminal."""
    by, tier = caller
    if team_running or by != "person" or tier == "owner":
        return None
    if parse_tier(tier) >= Tier.TERMINAL:
        return None
    return (
        f"This device is paired as {tier} and typing to the builder needs Terminal: with no team "
        "running, a steer is typed into its session. Change it under Devices on the PC."
    )


def manager_may(method: str, path: str) -> bool:
    """Whether the manager credential may make this request."""
    route = _route(method, path)
    return route in MANAGER_ROUTES
