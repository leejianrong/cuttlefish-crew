"""The fleet daemon's HTTP surface (ADR-0009).

FastAPI -- no new dependency: `satay[studio]` already pulls in FastAPI/uvicorn for
`satay.control.run_app` (ADR-0046), and `cuttlefish run --steerable` already made
that pin unconditional (Q46), not an opt-in extra of cuttlefish's own.

Loopback-only bind and a per-session bearer token (`x-cuttlefish-token`) -- the same
posture satay's own control API holds (ADR-0014), reused directly via
`satay.control.SecurityPolicy`/`generate_token`/`ensure_loopback_bind` rather than
reimplemented, since this daemon is a strictly higher-value target than a single
task's own control API: it can steer *every* registered project at once.

A non-loopback bind (ADR-0011, KAN-1706) switches onto a completely separate guard,
`cuttlefish.fleet.auth.SessionAuth` -- `create_app` treats either through the
`SecurityCheck` protocol and never needs to know which one is active.

`dashboard_dir` (ADR-0012, KAN-1707) optionally mounts the dashboard's own
production build (`frontend/dist`, `npm run build`) as static files alongside the
JSON API, so `cuttlefish serve` alone is a complete, one-process way to see the
dashboard -- registered *after* every `/api/...` route so it only ever catches
what those don't, and deliberately outside `_check_security`: the static shell
carries no secret of its own, same-origin API calls it makes are gated exactly
as before.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import json
import logging
import os
import secrets
import signal
import socket
import time
from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import satay.control
import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from cuttlefish import environment, envprep
from cuttlefish.artifacts import (
    ArtifactNotFoundError,
    ArtifactNotPreviewableError,
    ArtifactTooLargeError,
)
from cuttlefish.autopilot import Limits
from cuttlefish.config import ConfigError, validate_backend_name
from cuttlefish.delegate.consent import ConsentPolicyError, validate_allow_entry
from cuttlefish.delegate.never_allowed import NEVER_ALLOWED_SUMMARY
from cuttlefish.delegate.presets import (
    DEFAULT_PRESETS,
    PRESET_INFO,
    PRESETS,
    UnknownPresetError,
    validate_presets,
)
from cuttlefish.episodic.events import DelegateApprovalsSet
from cuttlefish.episodic.store import EpisodicEvent
from cuttlefish.fleet import hook_files, worktreeshare
from cuttlefish.fleet.auth import SecurityCheck, SessionAuth
from cuttlefish.fleet.autopilot import AutopilotError
from cuttlefish.fleet.daemon import (
    MAX_GOAL_CHARS,
    FleetDaemon,
    FleetError,
    RoleStart,
    SecretsUnavailableError,
    UnknownRoleError,
    UnpushedWorkError,
)
from cuttlefish.fleet.devices import Device, DeviceError
from cuttlefish.fleet.digest import DEFAULT_EVENTS
from cuttlefish.fleet.fs import FolderBrowser, NotAFolderError, OutsideBrowseRootsError
from cuttlefish.fleet.relay_link import DEVICE_HEADER, RelayLink, RelaySettings, TierRefusal
from cuttlefish.fleet.serve_token import load_or_create_token
from cuttlefish.fleet.stacks import StackError
from cuttlefish.fleet.stepup import StepUpError
from cuttlefish.fleet.tiers import DEFAULT_TIER, Tier, manager_may, parse_tier, steer_tier_refusal
from cuttlefish.fleet.workers import clean_synced
from cuttlefish.limits import LIMIT_SPECS, LimitsError, validate_limits
from cuttlefish.permissions import (
    ACCESS_LEVELS,
    DEFAULT_MODE,
    MODE_INFO,
    MODES,
    backend_notes,
)
from cuttlefish.projects.schedules import ScheduleNotFoundError, ScheduleStore
from cuttlefish.projects.store import (
    Project,
    ProjectNotFoundError,
    ProjectRootError,
    ProjectRootInUseError,
    RoleDefinition,
    check_root,
    check_root_free,
)
from cuttlefish.requests import (
    AlreadyResolvedError,
    HistoryEntry,
    PendingRequest,
    RequestError,
)
from cuttlefish.roles import (
    BUILTIN_ROLES,
    DEFAULT_TEMPLATE,
    TEMPLATES,
    UnknownTemplateError,
    is_default_prompt,
    template_roles,
)
from cuttlefish.secrets.store import DEFAULT_ENVIRONMENT, LOCAL_ACTOR, check_name
from cuttlefish.usage import BOARD, WARN_AT_PERCENT

#: Distinct from satay's own `x-satay-token` (ADR-0046) -- a fleet-daemon request
#: and a per-task steering request must never be confused for one another.
TOKEN_HEADER = "x-cuttlefish-token"

#: A password-mode response carries a fresh session token here when the caller's is past half its
#: life (ADR-0038); the dashboard keeps it, so a phone in use stays signed in.
TOKEN_REFRESH_HEADER = "x-cuttlefish-token-refresh"

#: Arbitrary, unregistered with IANA -- an operator with a real conflict overrides
#: it with `--port`, the same escape hatch `satay dev`'s own default port has.
DEFAULT_FLEET_PORT = 8420

#: Reachable with no credential at all in either auth mode (ADR-0011): the
#: dashboard must be able to tell which mode is active, and log in, before it
#: has ever held a token or session.
_PUBLIC_PATHS = frozenset({"/api/auth-mode", "/api/login"})

#: The route a Claude Code session's hook script posts to, and the header that authenticates it. A
#: separate token from the owner's: it can raise a Needs you card and cannot answer one (ADR-0040).
HOOK_PREFIX = "/api/hooks/"
HOOK_TOKEN_HEADER = "x-cuttlefish-hook-token"
_HOOK_BODY_LIMIT = 256 * 1024

_LOG = logging.getLogger(__name__)


def _worker_json(daemon: FleetDaemon, worker_id: str | None) -> dict[str, Any] | None:
    """Where a project runs when it is not here: the machine's name and whether it is reachable."""
    if worker_id is None:
        return None
    state = daemon.worker_state(worker_id)
    return {
        "id": worker_id,
        "name": state[0] if state else None,
        "online": bool(state and state[1]),
    }


def _project_json(daemon: FleetDaemon, project_id: str, *, summary: bool = False) -> dict[str, Any]:
    """A project as the dashboard and MCP see it. With `summary` (the list) a role's persona text
    is left out: it is over half the payload, and the list never shows it (CUT-192); a project's
    own route has it."""
    project = daemon.projects.get(project_id)
    journal = daemon.journal_view(project.id)
    return {
        "id": project.id,
        "name": project.name,
        "root": project.root,
        "secrets_scope": project.secrets_scope,
        "backend": project.backend,
        "terminal_command": project.terminal_command,
        "worktree_per_goal": project.worktree_per_goal,
        "worktree_share": {
            "dirs": list(project.worktree_share_dirs),
            "files": list(project.worktree_copy_files),
        },
        "worker": _worker_json(daemon, project.worker_id),
        "worker_handover": project.worker_handover,
        # Only when off: it is on for nearly every project and the list carries every one.
        **({} if project.continue_after_reset else {"continue_after_reset": False}),
        "is_manager": project.id == daemon.manager_project,
        "decision_wait_minutes": project.decision_wait_minutes,
        **(
            {"manager_budget": daemon.manager_budget()}
            if project.id == daemon.manager_project and not summary
            else {}
        ),
        "delegate_approvals": project.delegate_approvals,
        "tags": list(project.tags),
        "delegate_approvals_effective": daemon.delegates_approvals(project.id),
        "mode": project.mode,
        "env_prepare": project.env_prepare,
        "limits": dict(project.limits),
        # The list leaves out the default presets (7 KB over 100 projects, and the list never reads
        # them); a project that chose its own still has them, and its own route has them always.
        **(
            {}
            if summary and project.presets is None
            else {
                "presets": list(project.presets if project.presets is not None else DEFAULT_PRESETS)
            }
        ),
        "roles": [
            {
                "name": r.name,
                **({} if summary else {"persona": r.persona}),
                "backend": r.backend,
                "access": r.access,
                "limits": dict(r.limits),
                "secrets": list(r.secrets) if r.secrets is not None else None,
                "default_prompt": is_default_prompt(r),
            }
            for r in project.roles
        ],
        "last_team_id": project.last_team_id,
        # Whether the last team was started with a review gate: only then does a role that
        # is blocked after a round mean "waiting for your review" (the dashboard words it so).
        "require_approval": project.last_team_require_approval,
        "allow": [list(command) for command in project.allow],
        "running": daemon.is_running(project.id),
        "stopping": daemon.is_stopping(project.id),
        "status": journal.status,
        "role_info": daemon.role_info(project, journal.status, journal),
        "last_event_at": journal.last_event_at,
        # The goal branch's counts and PR state, from a background sweep (CUT-287); left out when
        # there is nothing to show, to keep the list small.
        **({"gs": stat} if summary and (stat := daemon.card_stat(project.id)) else {}),
        "budget": {"max_tokens": project.max_tokens, "max_cost_usd": project.max_cost_usd},
        "usage": {
            name: {"tokens": totals.tokens, "cost_usd": totals.cost_usd}
            for name, totals in journal.usage.items()
        },
    }


def _pending_json(daemon: FleetDaemon, pending: PendingRequest) -> dict[str, Any]:
    """A pending request as the dashboard shows it: the journaled (redacted) record, never the
    agent's raw command line (ADR-0028)."""
    record = pending.record
    try:
        project = daemon.projects.get(pending.project_id)
        project_name, project_root = project.name, project.root
    except ProjectNotFoundError:
        project_name, project_root = pending.project_id, None
    return {
        **dataclasses.asdict(record),
        "id": record.request_id,
        "state": "pending",
        "project_id": pending.project_id,
        "project_name": project_name,
        "project_root": project_root,
        "team_id": pending.team_id,
        # A `blocked` request has no deadline, and a `decision` has one only when its recommended
        # option is taken for you at the end of a wait (CUT-185): nothing is waiting to be denied.
        "expires_in_s": (
            None
            if record.kind == "blocked" or (record.kind == "decision" and not record.expires_at)
            else max(0, round((pending.deadline - datetime.now(UTC)).total_seconds()))
        ),
    }


def _resolved_json(project: Project, entry: HistoryEntry) -> dict[str, Any]:
    resolved = entry.resolved
    assert resolved is not None
    return {
        **dataclasses.asdict(entry.raised),
        "id": entry.raised.request_id,
        "state": resolved.resolution,
        "by": resolved.by,
        "rule": resolved.rule,
        "text": resolved.text,
        "project_id": project.id,
        "project_name": project.name,
        "raised_at": entry.raised_at.isoformat(),
        "resolved_at": entry.resolved_at.isoformat() if entry.resolved_at else None,
    }


_ANSWER_RESOLUTION = {
    "allow_once": "allowed_once",
    "allow_always": "allowed_always",
    "deny": "denied",
    "answer": "answered",
    "decline": "declined",
}


def _event_json(event: EpisodicEvent) -> dict[str, Any]:
    return {
        "seq": event.seq,
        "ts": event.ts.isoformat(),
        "event_type": type(event.payload).__name__,
        "payload": dataclasses.asdict(event.payload),
    }


def _roles_from_body(body: dict[str, Any]) -> tuple[RoleDefinition, ...]:
    """The request's roles; with none given, the named ``template`` (V4-B), else none."""
    if not body.get("roles") and body.get("template"):
        try:
            return template_roles(str(body["template"]))
        except UnknownTemplateError as exc:
            raise HTTPException(400, str(exc)) from exc
    return tuple(
        RoleDefinition(
            name=r["name"],
            persona=r.get("persona", ""),
            backend=_backend_from(r.get("backend")),
            access=_access_from(r.get("access")),
            limits=_limits_from(r.get("limits")),
            secrets=_secret_grants_from(r.get("secrets")),
        )
        for r in body.get("roles", [])
    )


def _limits_from(value: Any) -> dict[str, int]:
    """A request's limits (ADR-0030): known keys, whole numbers in range, ``null`` inherits."""
    try:
        return validate_limits(value)
    except LimitsError as exc:
        raise HTTPException(400, str(exc)) from exc


def _secret_grants_from(value: Any) -> tuple[str, ...] | None:
    """A role's allowed secret names: ``null`` is every name the project has (CUT-326)."""
    if value is None:
        return None
    if not isinstance(value, list):
        raise HTTPException(400, "'secrets' must be a list of names, or null for all")
    try:
        for name in value:
            check_name(str(name))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return tuple(sorted({str(name) for name in value}))


def _access_from(value: Any) -> str | None:
    """A role's optional access level: unset inherits the project's mode (``None``)."""
    if value in (None, ""):
        return None
    if value not in ACCESS_LEVELS:
        raise HTTPException(400, f"'access' must be one of {', '.join(ACCESS_LEVELS)}")
    return str(value)


def _presets_from(value: Any) -> tuple[str, ...] | None:
    """A request's optional command groups; unset keeps the defaults (`None`)."""
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        raise HTTPException(400, "'presets' must be a list of preset names")
    try:
        return validate_presets(value)
    except UnknownPresetError as exc:
        raise HTTPException(400, str(exc)) from exc


def _mode_from(value: Any) -> str:
    """A request's permission mode; unset is the default (standard)."""
    if value in (None, ""):
        return DEFAULT_MODE
    if value not in MODES:
        raise HTTPException(400, f"'mode' must be one of {', '.join(MODES)}")
    return str(value)


def _shell_limits() -> tuple[float, float]:
    """The shell's idle and hard-cap seconds, from the environment (defaults 10 min and 1 h)."""

    def seconds(name: str, default: float) -> float:
        try:
            return max(1.0, float(os.environ.get(name, default)))
        except ValueError:
            return default

    return seconds("CUTTLEFISH_SHELL_IDLE_S", 600.0), seconds("CUTTLEFISH_SHELL_MAX_S", 3600.0)


def _stepup_required() -> bool:
    """A shell needs a passkey ticket unless CUTTLEFISH_SHELL_STEPUP=off opts out (CUT-318)."""
    return os.environ.get("CUTTLEFISH_SHELL_STEPUP", "on").strip().lower() != "off"


def _terminal_command_from(value: Any) -> str | None:
    """A request's optional terminal command (ADR-0047): a non-empty string of at most 2000
    characters, or null to clear it."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > 2000 or "\x00" in value:
        raise HTTPException(400, "'terminal_command' must be a command of at most 2000 characters")
    return value.strip()


def _backend_from(value: Any) -> str | None:
    """A request's optional backend name (KAN-1809), validated the same way the
    environment variable is -- a typo is a 400 now, not a failed start later."""
    if value in (None, ""):
        return None
    try:
        return validate_backend_name(str(value), source="backend")
    except ConfigError as exc:
        raise HTTPException(400, str(exc)) from exc


def _allow_from_body(body: dict[str, Any]) -> tuple[tuple[str, ...], ...]:
    """The project's own commands off a request body, each checked as ``ConsentPolicy`` will
    read it (ADR-0028), so a bad entry is a 400 now and not a refused delegation later."""
    raw = body.get("allow", [])
    if not isinstance(raw, list):
        raise HTTPException(400, "allow must be a list of commands")
    entries: list[tuple[str, ...]] = []
    for command in raw:
        if not (isinstance(command, list) and all(isinstance(word, str) for word in command)):
            raise HTTPException(400, "each allowed command must be a list of words")
        try:
            validate_allow_entry(command)
        except ConsentPolicyError as exc:
            raise HTTPException(400, f"{' '.join(command)!r}: {exc}") from exc
        entries.append(tuple(command))
    return tuple(entries)


def _budget_from_body(body: dict[str, Any]) -> tuple[int | None, float | None]:
    """`(max_tokens, max_cost_usd)` off a request body (KAN-1712/ADR-0017) -- a
    missing key means "unset" (`None`), the same "omitted means unset" reading
    every other optional field on this surface already gets."""
    max_tokens = body.get("max_tokens")
    if max_tokens is not None and not isinstance(max_tokens, int):
        raise HTTPException(400, "'max_tokens', if given, must be an integer")
    max_cost_usd = body.get("max_cost_usd")
    if max_cost_usd is not None and not isinstance(max_cost_usd, int | float):
        raise HTTPException(400, "'max_cost_usd', if given, must be a number")
    return max_tokens, float(max_cost_usd) if max_cost_usd is not None else None


def _int(value: object, default: int) -> int:
    """A positive terminal dimension off the wire, or ``default``."""
    return (
        value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default
    )


def _is_iso(value: str) -> bool:
    """Whether `value` is an ISO 8601 UTC time as the daemon writes them (compared as text)."""
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return value.endswith("Z") and "T" in value


def _autopilot_limits(value: object) -> Limits | None:
    """Autopilot's limits off the wire (CUT-174): absent or false is off, true is the defaults,
    and an object sets any of ``hours``, ``tokens`` and ``nudges``. Anything else is a 400."""
    if value is None or value is False:
        return None
    if value is True:
        return Limits()
    if not isinstance(value, dict):
        raise HTTPException(400, "'autopilot' must be true, false or an object of limits")
    defaults = Limits()

    def number(key: str, low: float, high: float, default: float) -> float:
        raw = value.get(key, default)
        if isinstance(raw, bool) or not isinstance(raw, int | float) or not low <= raw <= high:
            raise HTTPException(400, f"autopilot '{key}' must be a number from {low:g} to {high:g}")
        return float(raw)

    return Limits(
        hours=number("hours", 0.1, 720, defaults.hours),
        tokens=int(number("tokens", 10_000, 1_000_000_000, defaults.tokens)),
        nudges=int(number("nudges", 1, 5000, defaults.nudges)),
    )


async def _json_body(request: Request) -> dict[str, Any]:
    """`request`'s JSON body, or a clean 400 -- never the raw `JSONDecodeError`
    FastAPI would otherwise turn into an unhandled 500 (reproduced live: a bare
    ``curl -X POST .../start`` with no body at all). Every handler below already
    validates its own parsed fields with an explicit `HTTPException(400, ...)`;
    a missing or malformed body is just an earlier instance of the same bad-input
    case, not a server error.
    """
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(400, f"request body must be valid JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise HTTPException(400, "request body must be a JSON object")
    return body


def create_app(
    daemon: FleetDaemon,
    *,
    security: SecurityCheck,
    login: SessionAuth | None = None,
    cors_origins: Collection[str] = (),
    dashboard_dir: Path | None = None,
    folders: FolderBrowser | None = None,
    relay: RelayLink | None = None,
    hook_token: str | None = None,
    manager_token: str | None = None,
) -> FastAPI:
    """`login` is only non-`None` in non-loopback/password mode (ADR-0011) -- it
    both backs `POST /api/login` and doubles as `security` in that mode, since
    `SessionAuth` implements `SecurityCheck` itself. `cors_origins` is the
    operator's own `--allow-origin` list, added to the loopback-only regex below
    rather than replacing it. `dashboard_dir` (ADR-0012), if given, must already
    exist -- an explicit request for a build that isn't there is a startup error,
    not a silent skip (`run_daemon`'s own job to tell the two cases apart).
    `folders` (V4-E, ADR-0026) backs the dashboard's folder picker; without one, those two
    routes answer 404 rather than browsing anything by default.
    """
    app = FastAPI(title="cuttlefish-crew fleet daemon")
    # Without one the hook route answers nothing, so a daemon built without hooks (a test of
    # something else) has no way in through it.
    hook_token = hook_token or secrets.token_urlsafe(32)
    # The manager's credential (ADR-0050): Approve tier, and only the routes in `MANAGER_ROUTES`.
    manager_token = manager_token or secrets.token_urlsafe(32)

    @app.middleware("http")
    async def _check_security(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # Only `/api/...` ever needs a credential (ADR-0012) -- the dashboard's own
        # static build, mounted below at "/" when `dashboard_dir` is given, carries
        # no secret of its own; gating page-load itself would just be friction with
        # no security benefit, since every API call it then makes is still checked.
        path = request.url.path
        if path.startswith(HOOK_PREFIX):
            # A session's hook script has its own token, which opens this one route and nothing else
            # (ADR-0040); neither the owner's session nor a paired device's tier applies to it.
            if not secrets.compare_digest(
                request.headers.get(HOOK_TOKEN_HEADER, "").encode(), hook_token.encode()
            ):
                return JSONResponse(status_code=401, content={"detail": "invalid hook token"})
            return await call_next(request)
        if path.startswith("/api/") and path not in _PUBLIC_PATHS:
            presented = request.headers.get(TOKEN_HEADER, "")
            if presented and secrets.compare_digest(presented.encode(), manager_token.encode()):
                if not manager_may(request.method, path):
                    _LOG.warning("manager token refused: %s %s", request.method, path)
                    return JSONResponse(
                        status_code=403,
                        content={
                            "detail": "The manager credential is held to the approve tier and "
                            "cannot reach this route."
                        },
                    )
                request.state.caller = ("manager", Tier.APPROVE.label)
                request.state.actor = "manager"
                return await call_next(request)
            request.state.caller = ("person", "owner")
            request.state.actor = "person:owner"
            try:
                security.check(
                    token=request.headers.get(TOKEN_HEADER),
                    host=request.headers.get("host"),
                    origin=request.headers.get("origin"),
                )
                if relay is not None and relay.guard.is_relay(request.headers.get(TOKEN_HEADER)):
                    # Through the relay: the connector vouches for who it is, and the daemon holds
                    # that device to its tier (ADR-0039).
                    device = relay.guard.authorize(
                        device_id=request.headers.get(DEVICE_HEADER),
                        method=request.method,
                        path=path,
                    )
                    request.state.caller = ("person", device.tier.label)
                    request.state.actor = f"device:{device.name}"
            except satay.control.AuthError as exc:
                _LOG.warning("%s %s rejected: %s %s", request.method, path, exc.status, exc.detail)
                return JSONResponse(status_code=exc.status, content={"detail": exc.detail})
        response = await call_next(request)
        if login is not None and path.startswith("/api/") and path != "/api/login":
            fresh = login.refresh(request.headers.get(TOKEN_HEADER))
            if fresh is not None:
                response.headers[TOKEN_REFRESH_HEADER] = fresh
        return response

    @app.exception_handler(StarletteHTTPException)
    async def _log_http_error(request: Request, exc: StarletteHTTPException) -> Response:
        # The dashboard only shows a generic line for a failed start; the real reason is
        # in `detail`, and until now nothing wrote it down (ADR-0029). A 404 is routine
        # (a missing asset, an unknown project) and stays at DEBUG.
        level = (
            logging.ERROR
            if exc.status_code >= 500
            else logging.DEBUG
            if exc.status_code == 404
            else logging.WARNING
        )
        _LOG.log(
            level,
            "%s %s -> %s: %s",
            request.method,
            request.url.path,
            exc.status_code,
            exc.detail,
            extra={"project": request.path_params.get("project_id", "")},
        )
        return await http_exception_handler(request, exc)

    # Registered *after* `_check_security` so it wraps *outside* it (Starlette
    # applies the most-recently-added middleware first) -- a browser's CORS
    # preflight `OPTIONS` never carries the token header at all, so it must be
    # answered by `CORSMiddleware` itself, before `_check_security` ever sees it,
    # or every cross-origin request would fail before the real one is even sent.
    # The dashboard frontend (`frontend/`) is a separate origin during development
    # (Vite's own dev server, a different port); CORS only lets a browser's JS
    # *read* the response -- `_check_security` above is still the actual auth
    # boundary. Loopback-only by default (ADR-0014); `cors_origins` (ADR-0011)
    # adds the operator's own explicit non-loopback allow-list on top -- never a
    # wildcard either way.
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"https?://(127\.0\.0\.1|\[::1\]|localhost)(:\d+)?",
        allow_origins=sorted(cors_origins),
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[TOKEN_REFRESH_HEADER],
    )

    @app.get("/api/auth-mode")
    async def auth_mode() -> dict[str, str]:
        return {"mode": "password" if login is not None else "token"}

    @app.post("/api/login")
    async def login_route(request: Request) -> dict[str, Any]:
        if login is None:
            raise HTTPException(404, "password login is not enabled for this daemon")
        body = await _json_body(request)
        password = body.get("password")
        if not password:
            raise HTTPException(400, "'password' is required")
        try:
            token = login.login(password)
        except satay.control.AuthError as exc:
            raise HTTPException(exc.status, exc.detail) from exc
        return {"token": token, "expires_in": login.ttl_seconds}

    def _relay() -> RelayLink:
        if relay is None:
            raise HTTPException(404, "this daemon was not started with --relay")
        return relay

    if relay is not None:

        def _worker_lookup(worker_id: str) -> tuple[str, bool] | None:
            found = relay.workers.find(worker_id)
            return None if found is None else (found.name, relay.liveness.online(found.id))

        daemon.placement.lookup = _worker_lookup

    @app.get("/api/relay")
    async def relay_info(request: Request) -> dict[str, Any]:
        if relay is None:
            return {"enabled": False}
        you = (
            relay.guard.device_for(request.headers)
            if relay.guard.is_relay(request.headers.get(TOKEN_HEADER))
            else None
        )
        return {
            "enabled": True,
            "url": relay.settings.browser_url,
            "page_url": relay.settings.page_url,
            "room": relay.room,
            "you": you.as_json() if you is not None else None,
        }

    def _origin(request: Request) -> str | None:
        return request.headers.get("origin")

    def _stepup(action: Callable[[], Any]) -> Any:
        try:
            return action()
        except StepUpError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/stepup")
    async def stepup_status() -> dict[str, Any]:
        """Passkey names and counts; the shell needs one (CUT-318). Never a key."""
        keys = daemon.stepup.names()
        return {"registered": len(keys), "passkeys": keys, "required": _stepup_required()}

    @app.post("/api/stepup/register-options")
    async def stepup_register_options(request: Request) -> Any:
        """The first passkey needs the code `cuttlefish serve` printed on the PC; later ones need a
        fresh ticket from an existing passkey."""
        body = await _json_body(request)
        if daemon.stepup.count() and not daemon.stepup.consume(body.get("ticket")):
            raise HTTPException(403, "Adding a passkey needs a fresh tap of an existing one.")
        options = _stepup(
            lambda: daemon.stepup.registration_options(_origin(request), code=body.get("code"))
        )
        return Response(options, media_type="application/json")

    @app.post("/api/stepup/register")
    async def stepup_register(request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        credential = body.get("credential")
        if not isinstance(credential, dict):
            raise HTTPException(400, "'credential' is required")
        name = body.get("name")
        _stepup(
            lambda: daemon.stepup.register(
                _origin(request), credential, name if isinstance(name, str) else ""
            )
        )
        return {"registered": daemon.stepup.count()}

    @app.post("/api/stepup/options")
    async def stepup_options(request: Request) -> Any:
        options = _stepup(lambda: daemon.stepup.authentication_options(_origin(request)))
        return Response(options, media_type="application/json")

    @app.post("/api/stepup/assert")
    async def stepup_assert(request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        credential = body.get("credential")
        if not isinstance(credential, dict):
            raise HTTPException(400, "'credential' is required")
        return {"ticket": _stepup(lambda: daemon.stepup.authenticate(_origin(request), credential))}

    @app.get("/api/devices")
    async def list_devices() -> dict[str, Any]:
        link = _relay()
        open_pairing = link.pairing.current()
        return {
            "devices": [d.as_json() for d in link.store.list()],
            "pending": [p.as_json() for p in link.pairing.pending()],
            "pairing": None if open_pairing is None else {"expires_at": open_pairing.expires_at},
        }

    @app.post("/api/devices/pairing")
    async def start_pairing() -> dict[str, Any]:
        payload, expires_at = _relay().start_pairing()
        return {"payload": payload, "expires_at": expires_at}

    @app.delete("/api/devices/pairing")
    async def cancel_pairing() -> dict[str, str]:
        _relay().pairing.cancel()
        return {"status": "cancelled"}

    def _tier_from(body: dict[str, Any], *, allowed: tuple[Tier, ...]) -> Tier | None:
        raw = body.get("tier")
        if raw is None:
            return None
        try:
            tier = parse_tier(str(raw))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if tier not in allowed:
            raise HTTPException(
                400,
                f"a device can only be confirmed as {allowed[0].label} or "
                f"{allowed[-1].label}; raise it afterwards",
            )
        return tier

    @app.post("/api/devices/pending/{pending_id}/confirm")
    async def confirm_device(pending_id: str, request: Request) -> dict[str, Any]:
        link = _relay()
        body = await _json_body(request)
        tier = _tier_from(body, allowed=(Tier.VIEW, Tier.APPROVE)) or DEFAULT_TIER
        try:
            device = link.pairing.confirm(pending_id, tier)
        except DeviceError as exc:
            raise HTTPException(409, str(exc)) from exc
        _LOG.info("device %s (%s) paired as %s", device.id, device.name, device.tier.label)
        return device.as_json()

    @app.post("/api/devices/pending/{pending_id}/reject")
    async def reject_device(pending_id: str) -> dict[str, str]:
        try:
            _relay().pairing.reject(pending_id)
        except DeviceError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"status": "rejected"}

    @app.patch("/api/devices/{device_id}")
    async def update_device(device_id: str, request: Request) -> dict[str, Any]:
        link = _relay()
        body = await _json_body(request)
        tier = _tier_from(body, allowed=tuple(t for t in Tier if t is not Tier.WORKER))
        if tier is None:
            raise HTTPException(400, "'tier' is required")
        try:
            device = link.store.set_tier(device_id, tier)
        except DeviceError as exc:
            raise HTTPException(404, str(exc)) from exc
        _LOG.info("device %s is now %s", device.id, device.tier.label)
        return device.as_json()

    @app.delete("/api/devices/{device_id}")
    async def revoke_device(device_id: str) -> dict[str, Any]:
        try:
            device = await _relay().revoke(device_id)
        except DeviceError as exc:
            raise HTTPException(404, str(exc)) from exc
        _LOG.info("device %s (%s) revoked", device.id, device.name)
        daemon.shells.kill_device(device_id)
        return device.as_json()

    @app.get("/api/shells")
    async def list_shells() -> dict[str, Any]:
        """The shells open right now: project, device and age (CUT-319)."""
        names = {p.id: p.name for p in daemon.projects.list()}
        return {
            "shells": [
                {**shell, "project": names.get(str(shell["project_id"]), shell["project_id"])}
                for shell in daemon.shells.list()
            ]
        }

    @app.post("/api/shells/{shell_id}/kill")
    async def kill_shell(shell_id: str) -> dict[str, Any]:
        if not daemon.shells.kill(shell_id):
            raise HTTPException(404, "no such open shell")
        return {"killed": shell_id}

    @app.post("/api/usage/refresh")
    async def refresh_usage(request: Request) -> dict[str, Any]:
        """Read Codex's usage windows now (`account/rateLimits/read`: no model call), for the usage
        card's button. A backend that cannot be asked says so."""
        backend = (await _json_body(request)).get("backend")
        if not isinstance(backend, str):
            raise HTTPException(400, "'backend' must be a backend name")
        try:
            await daemon.refresh_usage(backend)
        except FleetError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"local": BOARD.as_json(), "warn_at_percent": WARN_AT_PERCENT}

    @app.get("/api/usage")
    async def get_usage() -> dict[str, Any]:
        """What each agent backend has said about its usage limits on this machine, and when they
        reset (CUT-292). A backend that has said nothing reads `reported: false`; a worker's own
        is in `/api/workers`."""
        return {"local": BOARD.as_json(), "warn_at_percent": WARN_AT_PERCENT}

    @app.get("/api/workers")
    async def list_workers() -> dict[str, Any]:
        link = _relay()
        return {"workers": [link.liveness.as_json(w) for w in link.workers.list()]}

    @app.post("/api/workers/pairing")
    async def start_worker_pairing() -> dict[str, Any]:
        payload, expires_at = _relay().start_pairing("worker")
        return {"payload": payload, "expires_at": expires_at}

    @app.delete("/api/workers/{worker_id}")
    async def remove_worker(worker_id: str) -> dict[str, Any]:
        try:
            worker = await _relay().remove_worker(worker_id)
        except DeviceError as exc:
            raise HTTPException(404, str(exc)) from exc
        unplaced = await daemon.worker_removed(worker_id, worker.name)
        _LOG.info(
            "worker %s (%s) removed; %d project(s) unplaced", worker.id, worker.name, len(unplaced)
        )
        return worker.as_json()

    def _calling_worker(request: Request) -> Device:
        """The paired worker machine making this request through the relay, or a 403."""
        link = _relay()
        worker = (
            link.guard.device_for(request.headers)
            if link.guard.is_relay(request.headers.get(TOKEN_HEADER))
            else None
        )
        if worker is None or not worker.is_worker:
            raise HTTPException(403, "only a paired worker machine may do this")
        return worker

    @app.post("/api/worker/heartbeat")
    async def worker_heartbeat(request: Request) -> dict[str, str]:
        worker = _calling_worker(request)
        _relay().liveness.beat(worker.id, await _json_body(request))
        return {"status": "ok"}

    @app.post("/api/worker/sync")
    async def worker_sync(request: Request) -> dict[str, Any]:
        """The files this worker lacks of the controller's sync set (CUT-215), and the ones to drop.
        The set is already cleared of anything that looks like a secret."""
        _calling_worker(request)
        body = await _json_body(request)
        have = clean_synced(body.get("have")) or {}
        wanted = _relay().sync.get()
        manifest = wanted.manifest()
        return {
            "files": [
                {
                    "path": path,
                    "sha256": sha,
                    "content": base64.b64encode(wanted.files[path]).decode(),
                }
                for path, sha in manifest.items()
                if have.get(path) != sha
            ],
            "remove": [path for path in have if path not in manifest],
        }

    @app.post("/api/worker/stack")
    async def worker_stack(request: Request) -> dict[str, str]:
        """A worker says how a stack it was ordered to bring up or down went (CUT-216)."""
        worker = _calling_worker(request)
        body = await _json_body(request)
        try:
            daemon.stacks.report(
                worker.id,
                str(body.get("project_id", "")),
                body.get("state"),
                body.get("ports"),
                body.get("error"),
            )
        except StackError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"status": "ok"}

    @app.post("/api/worker/stack/pages/{request_id}")
    async def worker_stack_page(request_id: str, request: Request) -> dict[str, str]:
        """The page a worker fetched from its stack's port, for a person's waiting request."""
        worker = _calling_worker(request)
        body = await _json_body(request)
        try:
            content = base64.b64decode(str(body.get("body", "")), validate=True)
        except ValueError as exc:
            raise HTTPException(400, "'body' must be base64") from exc
        try:
            daemon.stacks.answer(
                worker.id, request_id, body.get("status"), body.get("content_type"), content
            )
        except StackError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"status": "ok"}

    @app.get("/api/projects/{project_id}/stack")
    async def get_stack(project_id: str) -> dict[str, Any]:
        try:
            return daemon.stack_status(project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/projects/{project_id}/stack/start")
    async def start_stack(project_id: str) -> dict[str, Any]:
        try:
            return await daemon.stack_start(project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except FleetError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/projects/{project_id}/stack/stop")
    async def stop_stack(project_id: str) -> dict[str, Any]:
        try:
            return await daemon.stack_stop(project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except FleetError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/projects/{project_id}/stack/page")
    async def stack_page(project_id: str, port: int, path: str = "/") -> Response:
        """A page from the running stack's published port, fetched by its worker. Served under a
        policy that gives it no access to the dashboard's origin, wherever it is opened."""
        try:
            page = await daemon.stack_page(project_id, port, path)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except FleetError as exc:
            raise HTTPException(409, str(exc)) from exc
        return Response(
            page.body,
            status_code=page.status,
            media_type=page.content_type,
            headers={
                "content-security-policy": "sandbox allow-scripts allow-forms",
                "x-content-type-options": "nosniff",
                "cache-control": "no-store",
            },
        )

    @app.post("/api/worker/work")
    async def worker_work(request: Request) -> dict[str, Any]:
        """What the worker should start or stop now; waits a few seconds for something."""
        worker = _calling_worker(request)
        body = await _json_body(request)
        wait = body.get("wait", 0)
        if not isinstance(wait, int | float):
            raise HTTPException(400, "'wait' must be a number of seconds")
        _relay().liveness.beat(worker.id)  # asking for work is a sign of life too
        running = body.get("running")
        if running is not None and not (
            isinstance(running, list) and all(isinstance(t, str) for t in running)
        ):
            raise HTTPException(400, "'running' must be a list of team ids")
        return await daemon.worker_claim(
            worker.id, float(wait), None if running is None else set(running)
        )

    @app.post("/api/worker/teams/{team_id}/events")
    async def worker_team_events(team_id: str, request: Request) -> dict[str, Any]:
        worker = _calling_worker(request)
        body = await _json_body(request)
        events = body.get("events")
        if not isinstance(events, list) or not all(isinstance(e, dict) for e in events):
            raise HTTPException(400, "'events' must be a list of events")
        try:
            return {
                "last_seq": await daemon.worker_events(
                    worker.id, team_id, events, body.get("dispatch")
                )
            }
        except FleetError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/worker/teams/{team_id}/finish")
    async def worker_team_finish(team_id: str, request: Request) -> dict[str, str]:
        worker = _calling_worker(request)
        body = await _json_body(request)
        status = body.get("status")
        if status not in ("completed", "failed", "stopped"):
            raise HTTPException(400, "'status' must be completed, failed or stopped")
        error = body.get("error")
        checkout = body.get("checkout")
        if checkout is not None and not isinstance(checkout, dict):
            raise HTTPException(400, "'checkout' must be an object")
        try:
            await daemon.worker_finished(
                worker.id,
                team_id,
                status,
                str(error)[:500] if error else None,
                checkout,
                body.get("dispatch"),
            )
        except FleetError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"status": "ok"}

    def _worker_target(body: dict[str, Any]) -> tuple[str | None, bool]:
        worker_id = body.get("worker_id")
        if worker_id is not None and not isinstance(worker_id, str):
            raise HTTPException(400, "'worker_id' must be a worker's id, or null")
        if worker_id is not None and daemon.worker_state(worker_id) is None:
            raise HTTPException(400, "there is no such worker; pair one under Devices")
        return worker_id, body.get("acknowledge_unpushed") is True

    def _unpushed(exc: UnpushedWorkError) -> JSONResponse:
        # A person must say they know before the code moves; the message names what is left.
        return JSONResponse({"detail": str(exc), "unpushed": True}, status_code=409)

    @app.patch("/api/projects/{project_id}/worker")
    async def place_project(project_id: str, request: Request) -> Response:
        """Run this project's teams on a worker machine, or (null) on this one. Applies to the next
        team: one that is running stays where it is, so stop it first, or move it."""
        worker_id, acknowledge = _worker_target(await _json_body(request))
        try:
            await daemon.place(project_id, worker_id, acknowledge=acknowledge)
            return JSONResponse(_project_json(daemon, project_id))
        except UnpushedWorkError as exc:
            return _unpushed(exc)
        except FleetError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/projects/{project_id}/move")
    async def move_project(project_id: str, request: Request) -> Response:
        """Move this project to another worker (or null: back to this machine), stopping its
        team and starting it again there. Refused with `unpushed` while the old machine may hold
        work that is not pushed, until `acknowledge_unpushed` is true; `restart` starts the team
        again even if it had already stopped (the refused first try of this move stopped it)."""
        body = await _json_body(request)
        worker_id, acknowledge = _worker_target(body)
        try:
            _moved, team_id = await daemon.move(
                project_id, worker_id, acknowledge=acknowledge, restart=body.get("restart") is True
            )
            return JSONResponse({**_project_json(daemon, project_id), "team_id": team_id})
        except UnpushedWorkError as exc:
            return _unpushed(exc)
        except FleetError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    def _browser() -> FolderBrowser:
        if folders is None:
            raise HTTPException(404, "this daemon was not started with a folder browser")
        return folders

    @app.get("/api/fs")
    async def list_folders(path: str | None = None) -> dict[str, Any]:
        browser = _browser()
        try:
            listing = await asyncio.to_thread(browser.list_folders, path)
        except OutsideBrowseRootsError as exc:
            raise HTTPException(403, str(exc)) from exc
        except NotAFolderError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {
            "path": listing.path,
            "root": listing.root,
            "roots": [str(root) for root in browser.roots],
            "parent": listing.parent,
            "truncated": listing.truncated,
            "folders": [
                {"name": f.name, "path": f.path, "is_git": f.is_git} for f in listing.folders
            ],
        }

    @app.get("/api/fs/inspect")
    async def inspect_folder(path: str) -> dict[str, Any]:
        browser = _browser()
        try:
            found = await asyncio.to_thread(browser.inspect, path)
        except OutsideBrowseRootsError as exc:
            raise HTTPException(403, str(exc)) from exc
        except NotAFolderError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {
            "path": found.path,
            "name": found.name,
            "is_git": found.is_git,
            "branch": found.branch,
            "dirty": found.dirty,
            "last_commit": found.last_commit,
            "languages": list(found.languages),
        }

    @app.get("/api/permissions")
    async def permissions_catalog() -> dict[str, Any]:
        return {
            "modes": [
                {"name": name, "title": title, "summary": summary}
                for name, (title, summary) in MODE_INFO.items()
            ],
            "presets": [
                {
                    "name": name,
                    "title": PRESET_INFO[name][0],
                    "summary": PRESET_INFO[name][1],
                    "commands": [" ".join(command) for command in commands],
                    "default": name in DEFAULT_PRESETS,
                }
                for name, commands in PRESETS.items()
            ],
            "never_allowed": [
                {"label": label, "summary": summary} for label, summary in NEVER_ALLOWED_SUMMARY
            ],
            "backends": [
                {"name": name, "when": when, "summary": summary}
                for name, when, summary in backend_notes(broker=daemon.broker_enabled())
            ],
        }

    @app.get("/api/limits")
    async def limits_catalog() -> dict[str, Any]:
        """The settings a project or a role may override, each with what it reads now when
        nothing is set (the environment variable, else the built-in default)."""
        return {
            "limits": [
                {
                    "key": spec.key,
                    "title": spec.title,
                    "summary": spec.summary,
                    "unit": spec.unit,
                    "minimum": spec.minimum,
                    "maximum": spec.maximum,
                    "default": spec.effective(),
                    "zero_means": spec.zero_means,
                }
                for spec in LIMIT_SPECS
            ]
        }

    @app.get("/api/roles")
    async def list_builtin_roles() -> dict[str, Any]:
        return {
            "roles": [
                {
                    "name": role.name,
                    "summary": role.summary,
                    "prompt": role.prompt,
                    "access": role.access,
                }
                for role in BUILTIN_ROLES.values()
            ]
        }

    @app.get("/api/templates")
    async def list_templates() -> dict[str, Any]:
        return {
            "default": DEFAULT_TEMPLATE,
            "templates": [
                {
                    "name": template.name,
                    "title": template.title,
                    "summary": template.summary,
                    "roles": list(template.roles),
                }
                for template in TEMPLATES.values()
            ],
        }

    @app.get("/api/projects")
    async def list_projects() -> dict[str, Any]:
        return {
            "projects": [_project_json(daemon, p.id, summary=True) for p in daemon.projects.list()]
        }

    @app.post("/api/projects", status_code=201)
    async def register_project(request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        name, root = body.get("name"), body.get("root")
        if not name or not root:
            raise HTTPException(400, "'name' and 'root' are required")
        max_tokens, max_cost_usd = _budget_from_body(body)
        try:
            check_root(root)
            check_root_free(root, daemon.projects.list())
            project = daemon.projects.register(
                name=name,
                root=root,
                secrets_scope=body.get("secrets_scope"),
                roles=_roles_from_body(body)
                or (() if "roles" in body else template_roles(DEFAULT_TEMPLATE)),
                allow=_allow_from_body(body),
                max_tokens=max_tokens,
                max_cost_usd=max_cost_usd,
                backend=_backend_from(body.get("backend")),
                mode=_mode_from(body.get("mode")),
                presets=_presets_from(body.get("presets")),
                terminal_command=_terminal_command_from(body.get("terminal_command")),
            )
        except (ProjectRootError, ProjectRootInUseError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return _project_json(daemon, project.id)

    @app.get("/api/projects/{project_id}")
    async def get_project(project_id: str) -> dict[str, Any]:
        try:
            return _project_json(daemon, project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/projects/{project_id}/environment")
    async def get_environment(project_id: str) -> dict[str, Any]:
        """What the project's files say it needs (ADR-0029, V5-E2): read-only, nothing is run.
        Off the event loop: the root may sit on a slow mount (WSL's /mnt/c)."""
        try:
            project = daemon.projects.get(project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        spec = await asyncio.to_thread(environment.detect, project.root)
        found = await asyncio.to_thread(envprep.plan, project.root, spec)
        return {
            **spec.to_json(),
            "prepare": {"setting": project.env_prepare, **found.to_json()},
        }

    @app.patch("/api/projects/{project_id}/environment")
    async def update_environment(project_id: str, request: Request) -> dict[str, Any]:
        """Whether cuttlefish installs this project's dependencies before a team starts:
        `ask` (the default), `auto` or `off` (ADR-0029, V5-E3)."""
        body = await _json_body(request)
        setting = body.get("prepare")
        if setting not in envprep.PREPARE_MODES:
            raise HTTPException(400, f"'prepare' must be one of {', '.join(envprep.PREPARE_MODES)}")
        try:
            daemon.projects.update_env_prepare(project_id, setting)
            return _project_json(daemon, project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/projects/{project_id}/events")
    async def get_events(project_id: str) -> dict[str, Any]:
        try:
            events = daemon.events(project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"events": [_event_json(event) for event in events]}

    @app.patch("/api/projects/{project_id}/roles")
    async def update_roles(project_id: str, request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        try:
            daemon.projects.update_roles(project_id, _roles_from_body(body))
            return _project_json(daemon, project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.patch("/api/projects/{project_id}/allow")
    async def update_allow(project_id: str, request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        try:
            daemon.projects.update_allow(project_id, _allow_from_body(body))
            return _project_json(daemon, project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.patch("/api/projects/{project_id}/presets")
    async def update_presets(project_id: str, request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        names = body.get("presets")
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise HTTPException(400, "'presets' must be a list of preset names")
        try:
            chosen = validate_presets(names)
            daemon.projects.update_presets(project_id, chosen)
            return _project_json(daemon, project_id)
        except UnknownPresetError as exc:
            raise HTTPException(400, str(exc)) from exc
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.patch("/api/projects/{project_id}/terminal-command")
    async def update_terminal_command(project_id: str, request: Request) -> dict[str, Any]:
        """Set, or with null clear, the command the project's tmux session runs (ADR-0047). It is
        an arbitrary shell command, so it is Admin. A session already running keeps its command."""
        body = await _json_body(request)
        if "terminal_command" not in body:
            raise HTTPException(400, "'terminal_command' is required; send null to clear it")
        command = _terminal_command_from(body["terminal_command"])
        try:
            daemon.projects.update_terminal_command(project_id, command)
            return _project_json(daemon, project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.patch("/api/projects/{project_id}/tags")
    async def update_tags(project_id: str, request: Request) -> dict[str, Any]:
        """Replace the project's free-form tags (CUT-191); an empty list clears them."""
        body = await _json_body(request)
        tags = body.get("tags")
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            raise HTTPException(400, "'tags' must be a list of strings")
        try:
            daemon.projects.update_tags(project_id, tags)
            return _project_json(daemon, project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.patch("/api/projects/{project_id}/continue-after-reset")
    async def update_continue_after_reset(project_id: str, request: Request) -> dict[str, Any]:
        """Whether Autopilot continues this project's builder once a usage limit resets (CUT-299).
        On unless turned off; it applies to a wait in progress too."""
        body = await _json_body(request)
        value = body.get("continue_after_reset")
        if not isinstance(value, bool):
            raise HTTPException(400, "'continue_after_reset' must be true or false")
        try:
            daemon.projects.update_continue_after_reset(project_id, value)
            return _project_json(daemon, project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.patch("/api/projects/{project_id}/worktree-per-goal")
    async def update_worktree_per_goal(project_id: str, request: Request) -> dict[str, Any]:
        """Run each new goal in its own git worktree and branch, or stop (ADR-0048). The next
        goal picks it up; a builder already running stays where it is."""
        body = await _json_body(request)
        value = body.get("worktree_per_goal")
        if not isinstance(value, bool):
            raise HTTPException(400, "'worktree_per_goal' must be true or false")
        try:
            daemon.projects.update_worktree_per_goal(project_id, value)
            return _project_json(daemon, project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.patch("/api/projects/{project_id}/worktree-share")
    async def update_worktree_share(project_id: str, request: Request) -> dict[str, Any]:
        """Which ignored directories each new goal's worktree links to, and which files it copies
        (CUT-296). Both empty by default; a path outside the project, a secret, or one git does not
        ignore is refused or skipped. Applies to the next goal's worktree."""
        body = await _json_body(request)
        try:
            project = daemon.projects.get(project_id)
            dirs = worktreeshare.validate_dirs(
                project.root, body.get("dirs", project.worktree_share_dirs)
            )
            files = worktreeshare.validate_files(
                project.root, body.get("files", project.worktree_copy_files)
            )
            daemon.projects.update_worktree_share(project_id, dirs, files)
            return _project_json(daemon, project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except worktreeshare.ShareError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.patch("/api/projects/{project_id}/decision-wait")
    async def update_decision_wait(project_id: str, request: Request) -> dict[str, Any]:
        """How many minutes a builder's decision waits before its recommended option is taken
        for you (CUT-185); null means it waits for you with no limit. A destructive option is
        never taken. Applies to the next decision."""
        body = await _json_body(request)
        minutes = body.get("decision_wait_minutes", False)
        if minutes is not None and (
            not isinstance(minutes, int) or isinstance(minutes, bool) or not 1 <= minutes <= 10080
        ):
            raise HTTPException(400, "'decision_wait_minutes' must be 1 to 10080, or null")
        try:
            daemon.projects.update_decision_wait(project_id, minutes)
            return _project_json(daemon, project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.patch("/api/projects/{project_id}/delegate-approvals")
    async def update_delegate_approvals(project_id: str, request: Request) -> dict[str, Any]:
        """Wake the manager for this project's permission requests, or not; null follows the
        daemon's setting (CUT-259, ADR-0053). The change is journaled."""
        body = await _json_body(request)
        if "delegate_approvals" not in body or not (
            body["delegate_approvals"] is None or isinstance(body["delegate_approvals"], bool)
        ):
            raise HTTPException(400, "'delegate_approvals' must be true, false or null")
        try:
            project = daemon.projects.update_delegate_approvals(
                project_id, body["delegate_approvals"]
            )
            daemon.append_session_event(project, DelegateApprovalsSet(project.delegate_approvals))
            return _project_json(daemon, project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    def _schedules() -> ScheduleStore:
        if daemon.schedules is None:
            raise HTTPException(404, "this daemon has no schedule store")
        return daemon.schedules

    @app.get("/api/projects/{project_id}/schedules")
    async def list_schedules(project_id: str) -> dict[str, Any]:
        try:
            daemon.projects.get(project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"schedules": [s.to_json() for s in _schedules().entries(project_id)]}

    @app.post("/api/projects/{project_id}/schedules")
    async def add_schedule(project_id: str, request: Request) -> dict[str, Any]:
        """Ask the project's builder for a goal on a recurrence, unattended (CUT-246, ADR-0051)."""
        body = await _json_body(request)
        goal, recurrence = body.get("goal"), body.get("recurrence")
        if not isinstance(goal, str) or not isinstance(recurrence, str):
            raise HTTPException(400, "'goal' and 'recurrence' are required text")
        if len(goal.strip()) > MAX_GOAL_CHARS:
            raise HTTPException(400, f"A goal is at most {MAX_GOAL_CHARS} characters.")
        grace, precheck = body.get("grace_minutes"), body.get("precheck")
        if grace is not None and (isinstance(grace, bool) or not isinstance(grace, int)):
            raise HTTPException(400, "'grace_minutes' must be a whole number of minutes")
        if precheck is not None and not isinstance(precheck, str):
            raise HTTPException(400, "'precheck' must be text")
        try:
            daemon.projects.get(project_id)
            return (
                _schedules()
                .add(
                    project_id,
                    goal,
                    recurrence,
                    now=datetime.now(UTC),
                    grace_minutes=grace,
                    precheck=precheck,
                )
                .to_json()
            )
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:  # RecurrenceError, or an empty goal
            raise HTTPException(400, str(exc)) from exc

    @app.patch("/api/schedules/{schedule_id}")
    async def update_schedule(schedule_id: str, request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise HTTPException(400, "'enabled' must be true or false")
        try:
            return _schedules().set_enabled(schedule_id, enabled, now=datetime.now(UTC)).to_json()
        except ScheduleNotFoundError as exc:
            raise HTTPException(404, f"no schedule {schedule_id!r}") from exc

    @app.delete("/api/schedules/{schedule_id}")
    async def delete_schedule(schedule_id: str) -> dict[str, str]:
        if not _schedules().remove(schedule_id):
            raise HTTPException(404, f"no schedule {schedule_id!r}")
        return {"status": "removed"}

    @app.patch("/api/projects/{project_id}/limits")
    async def update_limits(project_id: str, request: Request) -> dict[str, Any]:
        """Set (or, with an empty object, clear) the project's own limits. A team already
        running keeps the values it started with."""
        body = await _json_body(request)
        if "limits" not in body:
            raise HTTPException(400, "'limits' is required; send {} to clear them")
        limits = _limits_from(body.get("limits"))
        try:
            daemon.projects.update_limits(project_id, limits)
            return _project_json(daemon, project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.patch("/api/projects/{project_id}/mode")
    async def update_mode(project_id: str, request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        mode = _mode_from(body.get("mode"))
        try:
            daemon.projects.update_mode(project_id, mode)
            return _project_json(daemon, project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.patch("/api/projects/{project_id}/budget")
    async def update_budget(project_id: str, request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        max_tokens, max_cost_usd = _budget_from_body(body)
        try:
            daemon.projects.update_budget(
                project_id, max_tokens=max_tokens, max_cost_usd=max_cost_usd
            )
            return _project_json(daemon, project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    # -- secrets: names out, values in; one passkey-gated reveal route (ADR-0006, CUT-329) ----

    async def _secret_value(request: Request) -> str:
        body = await _json_body(request)
        value = body.get("value")
        if not isinstance(value, str):
            raise HTTPException(400, "'value' (a string) is required")
        return value

    def _env(request: Request) -> str:
        return request.query_params.get("env") or DEFAULT_ENVIRONMENT

    def _actor(request: Request) -> str:
        actor: str = getattr(request.state, "actor", LOCAL_ACTOR)
        return actor

    def _stepped_up(request: Request, *, always: bool = False) -> None:
        """A paired device's secret edit, and any reveal, needs a fresh passkey ticket in
        ``x-stepup-ticket`` (CUT-329). The owner's own browser edits as before; ``always`` is for a
        reveal, which asks the owner too."""
        if not _stepup_required() or not (always or _actor(request).startswith("device:")):
            return
        if not daemon.stepup.consume(request.headers.get("x-stepup-ticket")):
            raise HTTPException(403, "Tap your passkey to do this.")

    @app.get("/api/projects/{project_id}/secrets")
    async def list_project_secrets(project_id: str, request: Request) -> dict[str, Any]:
        try:
            return daemon.list_secrets(project_id, _env(request))
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except SecretsUnavailableError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.put("/api/projects/{project_id}/secrets/{name}")
    async def set_project_secret(project_id: str, name: str, request: Request) -> dict[str, Any]:
        _stepped_up(request)
        value = await _secret_value(request)
        try:
            daemon.set_secret(project_id, name, value, _env(request), _actor(request))
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except SecretsUnavailableError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"name": name, "scope": "project"}

    @app.delete("/api/projects/{project_id}/secrets/{name}")
    async def delete_project_secret(project_id: str, name: str, request: Request) -> dict[str, Any]:
        _stepped_up(request)
        try:
            removed = daemon.delete_secret(project_id, name, _env(request), _actor(request))
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except SecretsUnavailableError as exc:
            raise HTTPException(409, str(exc)) from exc
        if not removed:
            raise HTTPException(404, f"no secret {name!r} for this project")
        return {"name": name, "scope": "project"}

    @app.get("/api/projects/{project_id}/secrets/{name}/history")
    async def project_secret_history(
        project_id: str, name: str, request: Request
    ) -> dict[str, Any]:
        try:
            return {"versions": daemon.secret_history(project_id, name, _env(request))}
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except SecretsUnavailableError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/projects/{project_id}/secrets/{name}/rollback")
    async def rollback_project_secret(
        project_id: str, name: str, request: Request
    ) -> dict[str, Any]:
        version = (await _json_body(request)).get("version")
        if not isinstance(version, int) or isinstance(version, bool):
            raise HTTPException(400, "'version' (an integer) is required")
        try:
            new = daemon.rollback_secret(project_id, name, version, _env(request), _actor(request))
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except SecretsUnavailableError as exc:
            raise HTTPException(409, str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(404, f"{name} has no version {version}") from exc
        return {"name": name, "version": new}

    @app.post("/api/secrets/reveal")
    async def reveal_secret(request: Request) -> dict[str, Any]:
        """One secret's value, for the owner to read for a few seconds (CUT-329). Needs a passkey
        ticket whoever asks, and writes a `reveal` audit line. Admin tier."""
        _stepped_up(request, always=True)
        body = await _json_body(request)
        project_id, name = body.get("project_id"), body.get("name")
        if not isinstance(name, str) or not (project_id is None or isinstance(project_id, str)):
            raise HTTPException(400, "'name' and an optional 'project_id' are required")
        raw_env = body.get("env")
        env = raw_env if isinstance(raw_env, str) else DEFAULT_ENVIRONMENT
        try:
            value = daemon.reveal_secret(project_id, name, env, _actor(request))
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except SecretsUnavailableError as exc:
            raise HTTPException(409, str(exc)) from exc
        if value is None:
            raise HTTPException(404, f"no secret {name!r}")
        return {"value": value}

    @app.get("/api/secrets/audit")
    async def secrets_audit(request: Request) -> dict[str, Any]:
        raw = request.query_params.get("limit", "50")
        limit = min(max(int(raw), 1), 500) if raw.isdigit() else 50
        try:
            return {"lines": daemon.secrets_audit(limit)}
        except SecretsUnavailableError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/secrets")
    async def list_shared_secrets() -> dict[str, Any]:
        return daemon.list_shared_secrets()

    @app.put("/api/secrets/{name}")
    async def set_shared_secret(name: str, request: Request) -> dict[str, Any]:
        _stepped_up(request)
        value = await _secret_value(request)
        try:
            daemon.set_secret(None, name, value, actor=_actor(request))
        except SecretsUnavailableError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"name": name, "scope": "shared"}

    @app.delete("/api/secrets/{name}")
    async def delete_shared_secret(name: str, request: Request) -> dict[str, Any]:
        _stepped_up(request)
        try:
            removed = daemon.delete_secret(None, name, actor=_actor(request))
        except SecretsUnavailableError as exc:
            raise HTTPException(409, str(exc)) from exc
        if not removed:
            raise HTTPException(404, f"no shared secret {name!r}")
        return {"name": name, "scope": "shared"}

    @app.delete("/api/projects/{project_id}", status_code=204)
    async def deregister_project(project_id: str) -> None:
        if daemon.stacks.active(project_id):
            raise HTTPException(
                409, "this project has a compose stack on a worker; stop the stack first"
            )
        if not daemon.projects.deregister(project_id):
            raise HTTPException(404, f"project {project_id!r} not found")

    @app.post("/api/projects/{project_id}/start")
    async def start_project(project_id: str, request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        roles: list[RoleStart] = [
            {"name": r["name"], "text": r["text"]} for r in body.get("roles", [])
        ]
        if not roles:
            raise HTTPException(400, "'roles' must have at least one {name, text}")
        require_approval = bool(body.get("require_approval", False))
        prepare = body.get("prepare")
        if prepare not in (None, "yes", "skip"):
            raise HTTPException(400, '\'prepare\', if given, must be "yes" or "skip"')
        try:
            team_id = await daemon.start(
                project_id, roles, require_approval=require_approval, prepare=prepare
            )
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except UnknownRoleError as exc:
            raise HTTPException(400, str(exc)) from exc
        except FleetError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"team_id": team_id}

    @app.post("/api/projects/{project_id}/stop")
    async def stop_project(project_id: str) -> dict[str, Any]:
        try:
            await daemon.stop(project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except FleetError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"status": "stopping"}

    @app.post("/api/projects/{project_id}/kill")
    async def kill_project(project_id: str) -> dict[str, Any]:
        """Stop everything this project is running: its team and its builder (CUT-186)."""
        try:
            return {"stopped": await daemon.kill(project_id)}
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/kill-all")
    async def kill_all() -> dict[str, Any]:
        """Stop everything on every project (CUT-186). The same tier as a single Stop, so a paired
        phone can press it."""
        stopped = await daemon.kill_all()
        return {"stopped": stopped, "projects": len(stopped)}

    @app.get("/api/projects/{project_id}/artifacts")
    async def list_artifacts(project_id: str) -> dict[str, Any]:
        """The files in the project's ``.cuttlefish/artifacts/`` (CUT-97), newest first."""
        try:
            found = await daemon.list_artifacts(project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"artifacts": [a.to_json() for a in found]}

    @app.get("/api/projects/{project_id}/artifacts/file")
    async def read_artifact(project_id: str, path: str) -> Response:
        """One artifact file, as data. The browser renders nothing itself (HTML goes out as text)
        and the headers say so, so a file opened directly still runs nothing."""
        try:
            body, content_type = await daemon.read_artifact(project_id, path)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ArtifactNotFoundError as exc:
            raise HTTPException(404, "no such artifact") from exc
        except ArtifactNotPreviewableError as exc:
            raise HTTPException(415, "this kind of file is listed but not shown") from exc
        except ArtifactTooLargeError as exc:
            raise HTTPException(413, "this file is too large to show") from exc
        return Response(
            body,
            media_type=content_type,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox; default-src 'none'",
                "Cache-Control": "no-store",
            },
        )

    @app.post("/api/hooks/claude-code/{project_id}")
    async def claude_hook(project_id: str, request: Request) -> dict[str, Any]:
        """A hook of the project's Claude Code session (ADR-0040). A permission hook is held here
        until a person answers or the window ends; the answer is `{}` for no decision."""
        length = int(request.headers.get("content-length") or 0)
        if length > _HOOK_BODY_LIMIT:
            raise HTTPException(413, "hook payload too large")
        body = await _json_body(request)

        async def gone() -> None:
            while not await request.is_disconnected():
                await asyncio.sleep(1.0)

        try:
            return await daemon.claude_hook(project_id, body, gone)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/projects/{project_id}/agent-session")
    async def agent_session(project_id: str) -> dict[str, Any]:
        try:
            return (await daemon.agent_session(project_id)).to_json()
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/projects/{project_id}/agent-session/start")
    async def start_agent_session(project_id: str, request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        backend = body.get("backend")
        if backend is not None and not isinstance(backend, str):
            raise HTTPException(400, "'backend', if given, must be a string")
        try:
            return (await daemon.start_agent_session(project_id, backend)).to_json()
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (FleetError, ConfigError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/projects/{project_id}/chat")
    async def get_chat(project_id: str, after: int | None = None) -> dict[str, Any]:
        """The project's chat thread (CUT-172), read from the agent's own record. ``after`` is the
        ``cursor`` of the previous answer; leave it out for the first read."""
        if after is not None and after < 0:
            raise HTTPException(400, "'after' must not be negative")
        try:
            return await daemon.chat(project_id, after)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/projects/{project_id}/chat")
    async def send_chat(project_id: str, request: Request) -> dict[str, str]:
        """Say something to the builder (CUT-173): the text is pasted into its session and sent.
        Typed access, like the terminal, so the Terminal tier. 409 says why it was not sent."""
        body = await _json_body(request)
        text = body.get("text")
        if not isinstance(text, str):
            raise HTTPException(400, "'text' is required")
        try:
            return await daemon.send_chat(project_id, text)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except FleetError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/projects/{project_id}/overview")
    async def get_overview(project_id: str, since: str | None = None) -> dict[str, Any]:
        """The goal, Autopilot, a timeline and the digest of what happened since `since` (an ISO
        8601 time the page remembers from its last visit), all derived on the spot (CUT-176)."""
        if since is not None and not _is_iso(since):
            raise HTTPException(400, "'since' must be an ISO 8601 time, like 2026-10-22T09:00:00Z")
        try:
            return await daemon.overview(project_id, since)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/projects/{project_id}/digest")
    async def get_digest(project_id: str, events: int = DEFAULT_EVENTS) -> dict[str, Any]:
        """The compact digest of one project: status, last events, blockers, pending requests and
        spend, with no code, output or secrets (CUT-150, `docs/digest.md`)."""
        try:
            return await daemon.digest(project_id, events)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/projects/{project_id}/autopilot")
    async def get_autopilot(project_id: str) -> dict[str, Any]:
        """Autopilot's state, the plan checklist and what the run has used (CUT-174)."""
        try:
            return await daemon.autopilot_status(project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/projects/{project_id}/autopilot/{action}")
    async def autopilot_action(project_id: str, action: str) -> dict[str, Any]:
        """Approve the plan, pause, resume, stop, or ask for the next step now. Each is a fixed
        action, never free text, so they are Approve tier and not typed access."""
        try:
            return await daemon.autopilot_action(project_id, action)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (FleetError, AutopilotError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/projects/{project_id}/goal")
    async def get_goal(project_id: str) -> dict[str, Any]:
        try:
            return {"goal": await daemon.goal(project_id)}
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/projects/{project_id}/goal")
    async def give_goal(project_id: str, request: Request) -> dict[str, Any]:
        """Give the project's builder a goal (CUT-171): start its session with the goal as the
        first message. 409 when it cannot (already running, or a backend with no first message)."""
        body = await _json_body(request)
        text, backend = body.get("text"), body.get("backend")
        if not isinstance(text, str):
            raise HTTPException(400, "'text' is required")
        if backend is not None and not isinstance(backend, str):
            raise HTTPException(400, "'backend', if given, must be a string")
        limits = _autopilot_limits(body.get("autopilot"))
        try:
            goal, session = await daemon.give_goal(project_id, text, backend, autopilot=limits)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (FleetError, ConfigError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"goal": goal, "session": session.to_json()}

    @app.get("/api/projects/{project_id}/goal/diff")
    async def get_goal_diff(project_id: str) -> dict[str, Any]:
        """The last goal's branch diff against its base, files and hunks, read from git now
        (CUT-289). A refusal is a 200 with `ok: false`, a `code` and a plain `reason`."""
        try:
            return (await daemon.goal_diff(project_id)).to_json()
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/projects/{project_id}/goal/diff/stat")
    async def get_goal_stat(project_id: str) -> dict[str, Any]:
        """Only the counts of the goal's diff (files, added, removed, uncommitted), no patch: cheap
        to poll (CUT-286). Same refusals as the diff."""
        try:
            return (await daemon.goal_stat(project_id)).to_json()
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/projects/{project_id}/goal/pull-request")
    async def get_goal_pull_request(project_id: str) -> dict[str, Any]:
        """The goal's pull request: state, review and each check's name and result, read with the
        machine's `gh` (CUT-242). A quiet `ok: false` with a `code` when there is none."""
        try:
            return (await daemon.pr_status(project_id)).to_json()
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/projects/{project_id}/goal/pull-request/comments")
    async def get_goal_pr_comments(project_id: str) -> dict[str, Any]:
        """The pull request's review text (reviews, comments, inline comments), scrubbed and
        bounded, for the page to offer to send to the builder (CUT-293). Approve tier: it is other
        people's free text, and sending it on is the only use."""
        try:
            return (await daemon.pr_comments(project_id)).to_json()
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/projects/{project_id}/pull-request")
    async def open_pull_request(project_id: str, request: Request) -> dict[str, Any]:
        """Open a pull request for the goal's branch with the machine's own `gh` login (CUT-241,
        ADR-0049). `push: true` pushes the branch to origin first. A refusal is a 200 with
        `ok: false`, a `code` and a plain `reason`; nothing is merged from here."""
        body = await _json_body(request)
        push = body.get("push", False)
        if not isinstance(push, bool):
            raise HTTPException(400, "'push' must be true or false")
        try:
            return (await daemon.open_pull_request(project_id, push=push)).to_json()
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/projects/{project_id}/goal/worktree/remove")
    async def remove_goal_worktree(project_id: str, request: Request) -> dict[str, Any]:
        """Remove the last goal's git worktree (CUT-250). `delete_branch: true` also deletes its
        branch, only if merged. A refusal (uncommitted changes, a running builder) is a 200 with
        `ok: false`, a `code` and a plain `reason`."""
        body = await _json_body(request)
        delete_branch = body.get("delete_branch", False)
        if not isinstance(delete_branch, bool):
            raise HTTPException(400, "'delete_branch' must be true or false")
        try:
            result = await daemon.remove_goal_worktree(project_id, delete_branch=delete_branch)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        return result.to_json()

    @app.post("/api/projects/{project_id}/agent-session/stop")
    async def stop_agent_session(project_id: str) -> dict[str, Any]:
        try:
            return (await daemon.stop_agent_session(project_id)).to_json()
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.websocket("/api/projects/{project_id}/terminal")
    async def terminal(websocket: WebSocket, project_id: str) -> None:
        """A terminal onto the project's agent session (CUT-96, ADR-0035).

        A browser cannot set a header on a websocket, and a token in the URL would reach logs, so
        the first message is `{"type": "auth", "token": ...}`, checked with the same guard as every
        other route, with the handshake's own `Host` and `Origin`. Then `{"type": "ready"}`, and
        from there binary frames are the terminal's bytes in both directions, and a text frame
        `{"type": "resize", "cols": N, "rows": N}` resizes it. The auth message may add
        `"kind": "shell"` for the person's own shell in the project folder (CUT-170); the default
        is the agent's session. Both are the same route, so both sit in the Terminal tier."""
        await websocket.accept()
        try:
            first = json.loads(await asyncio.wait_for(websocket.receive_text(), 10))
            token = first.get("token") if isinstance(first, dict) else None
            if not isinstance(first, dict) or first.get("type") != "auth":
                raise ValueError("expected an auth message first")
            try:
                security.check(
                    token=token if isinstance(token, str) else None,
                    host=websocket.headers.get("host"),
                    origin=websocket.headers.get("origin"),
                )
            except TypeError as exc:
                # satay's own check compares tokens as `str` and raises on non-ASCII text, which a
                # websocket message (unlike a header) can carry. It is a wrong token all the same.
                raise satay.control.AuthError(401, "invalid token") from exc
            if relay is not None and relay.guard.is_relay(
                token if isinstance(token, str) else None
            ):
                device = first.get("device")
                relay.guard.authorize(
                    device_id=device if isinstance(device, str) else None,
                    method="WS",
                    path=f"/api/projects/{project_id}/terminal",
                )
        except satay.control.AuthError as exc:
            _LOG.warning("terminal for %s rejected: %s %s", project_id, exc.status, exc.detail)
            if isinstance(exc, TierRefusal):
                await websocket.close(code=4403, reason=str(exc.detail)[:120])
            else:
                await websocket.close(code=4401, reason="not authorised")
            return
        except (ValueError, TimeoutError, WebSocketDisconnect):
            await websocket.close(code=4400, reason="expected an auth message")
            return
        raw_size = first.get("size")
        size: dict[str, Any] = raw_size if isinstance(raw_size, dict) else {}
        raw_kind = first.get("kind")
        kind = raw_kind if isinstance(raw_kind, str) else "agent"
        if (
            kind == "shell"
            and _stepup_required()
            and not daemon.stepup.consume(first.get("ticket"))
        ):
            await websocket.close(code=4403, reason="Tap your passkey to open a shell.")
            return
        try:
            attach = await daemon.open_terminal(
                project_id,
                cols=_int(size.get("cols"), 120),
                rows=_int(size.get("rows"), 32),
                kind=kind,
            )
        except ProjectNotFoundError:
            await websocket.close(code=4404, reason="no such project")
            return
        except FleetError as exc:
            await websocket.close(code=4404, reason=str(exc)[:120])
            return
        await websocket.send_text(json.dumps({"type": "ready"}))
        opened = time.monotonic()
        last_input = opened
        raw_device = first.get("device")
        device = raw_device if isinstance(raw_device, str) else "local"
        entry = daemon.shells.add(project_id, device) if kind == "shell" else None

        async def watchdog() -> str:
            """A shell closes after ``CUTTLEFISH_SHELL_IDLE_S`` without input from the person and
            at ``CUTTLEFISH_SHELL_MAX_S`` whatever they do (CUT-318). Output does not count as
            activity: a forgotten ``tail -f`` must not keep a shell open. A minute before the idle
            close (half the idle time when that is shorter) the client gets a ``warning``; any
            input, or a ``keepalive`` message, resets the clock (CUT-399)."""
            idle_s, cap_s = _shell_limits()
            lead = min(60.0, idle_s / 2)
            warned_for = -1.0
            while True:
                if entry is not None and entry.ended.is_set():
                    return "killed"
                now = time.monotonic()
                if now - opened >= cap_s:
                    return "cap"
                if now - last_input >= idle_s:
                    return "idle"
                if now - last_input >= idle_s - lead and warned_for != last_input:
                    warned_for = last_input
                    with contextlib.suppress(RuntimeError, WebSocketDisconnect):
                        await websocket.send_text(
                            json.dumps({"type": "warning", "seconds": round(lead)})
                        )
                await asyncio.sleep(min(1.0, cap_s - (now - opened), idle_s - (now - last_input)))

        async def to_client() -> None:
            async for chunk in attach.read():
                await websocket.send_bytes(chunk)

        async def from_client() -> None:
            nonlocal last_input
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    return
                last_input = time.monotonic()
                if message.get("bytes") is not None:
                    await attach.write(message["bytes"])
                elif message.get("text"):
                    try:
                        control = json.loads(message["text"])
                    except ValueError:
                        continue
                    if isinstance(control, dict) and control.get("type") == "resize":
                        attach.resize(_int(control.get("cols"), 120), _int(control.get("rows"), 32))

        pumps: list[asyncio.Task[Any]] = [
            asyncio.create_task(to_client()),
            asyncio.create_task(from_client()),
        ]
        guard = asyncio.create_task(watchdog()) if kind == "shell" else None
        if guard:
            _LOG.info("shell opened: project=%s device=%s", project_id, device)
        reason = "closed"
        try:
            await asyncio.wait(
                [*pumps, *([guard] if guard else [])], return_when=asyncio.FIRST_COMPLETED
            )
            if guard and guard.done():
                reason = guard.result()
                with contextlib.suppress(RuntimeError, WebSocketDisconnect):
                    await websocket.send_text(json.dumps({"type": "closed", "reason": reason}))
        finally:
            if entry is not None:
                daemon.shells.remove(entry)
            if guard:
                _LOG.info(
                    "shell closed: project=%s device=%s reason=%s seconds=%d",
                    project_id, device, reason, time.monotonic() - opened,
                )  # fmt: skip
                pumps.append(guard)
            for task in pumps:
                task.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            await attach.close()
            # Already closed by the peer, or by uvicorn at shutdown (Ctrl-C with a browser open).
            with contextlib.suppress(RuntimeError, WebSocketDisconnect):
                if reason in ("idle", "cap", "killed"):
                    await websocket.close(code=4408, reason=f"shell closed: {reason}")
                else:
                    await websocket.close()

    @app.post("/api/projects/{project_id}/steer")
    async def steer_project(project_id: str, request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        role, text = body.get("role"), body.get("text")
        if not text:
            raise HTTPException(400, "'text' is required")
        try:
            if request.state.caller[0] == "manager":
                daemon.check_manager_may_touch(project_id)
            refusal = steer_tier_refusal(
                request.state.caller, team_running=daemon.steer_reaches_a_team(project_id)
            )
            if refusal:
                raise HTTPException(403, refusal)
            await daemon.steer(project_id, role, text)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except RequestError as exc:  # the manager's own project
            raise HTTPException(exc.status, str(exc)) from exc
        except FleetError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"status": "sent"}

    @app.post("/api/projects/{project_id}/approve")
    async def approve_project(project_id: str, request: Request) -> dict[str, Any]:
        body = await _json_body(request)
        role, approved = body.get("role"), body.get("approved")
        if not role or not isinstance(approved, bool):
            raise HTTPException(400, "'role' (str) and 'approved' (bool) are required")
        comment = body.get("comment")
        if comment is not None and not isinstance(comment, str):
            raise HTTPException(400, "'comment', if given, must be a string")
        if not approved and not comment:
            raise HTTPException(400, "a rejection needs a non-empty 'comment'")
        try:
            await daemon.approve(project_id, role, approved=approved, comment=comment)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except FleetError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"status": "sent"}

    @app.get("/api/requests")
    async def list_requests() -> dict[str, Any]:
        return {"requests": [_pending_json(daemon, p) for p in daemon.requests.pending()]}

    @app.get("/api/projects/{project_id}/requests")
    async def list_project_requests(project_id: str) -> dict[str, Any]:
        try:
            project = daemon.projects.get(project_id)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {
            "pending": [_pending_json(daemon, p) for p in daemon.requests.pending(project_id)],
            "resolved": [_resolved_json(project, e) for e in daemon.request_history(project_id)],
        }

    @app.post("/api/projects/{project_id}/requests/{request_id}/answer")
    async def answer_request(project_id: str, request_id: str, request: Request) -> Response:
        body = await _json_body(request)
        answer, rule, text = body.get("answer"), body.get("rule"), body.get("text")
        if not isinstance(answer, str):
            raise HTTPException(400, "'answer' (str) is required")
        if rule is not None and not (
            isinstance(rule, list) and all(isinstance(w, str) for w in rule)
        ):
            raise HTTPException(400, "'rule', if given, must be a list of words")
        if text is not None and not isinstance(text, str):
            raise HTTPException(400, "'text', if given, must be a string")
        by, tier = request.state.caller
        try:
            outcome = daemon.answer_request(
                project_id, request_id, answer, rule=rule, text=text, by=by, tier=tier
            )
            already = False
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except AlreadyResolvedError as exc:
            outcome = exc.outcome
            if (
                outcome.by != by
                or outcome.resolution != _ANSWER_RESOLUTION.get(answer)
                or (answer == "answer" and (text or "").strip() != outcome.text)
            ):
                return JSONResponse(
                    status_code=409,
                    content={
                        "detail": str(exc),
                        "resolution": outcome.resolution,
                        "by": outcome.by,
                    },
                )
            already = True  # the same answer again: done, not an error
        except RequestError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        result: dict[str, Any] = {
            "request_id": outcome.request_id,
            "resolution": outcome.resolution,
            "by": outcome.by,
            "rule": list(outcome.rule) if outcome.rule else None,
            "already": already,
        }
        if outcome.resolution == "denied" and answer.startswith("allow") and outcome.text:
            result["refused"] = outcome.text  # never-allowed: denied whatever the answer (ADR-0046)
        return JSONResponse(result)

    @app.post("/api/projects/{project_id}/decisions")
    async def raise_decision(project_id: str, request: Request) -> dict[str, Any]:
        """Put a choice to the person: a question, two to four options and the recommended one
        (ADR-0046). It waits until answered; nothing picks an option on its own."""
        body = await _json_body(request)
        question, options, recommended = (
            body.get("question"),
            body.get("options"),
            body.get("recommended"),
        )
        if (
            not isinstance(question, str)
            or not isinstance(recommended, str)
            or not (isinstance(options, list) and all(isinstance(o, str) for o in options))
        ):
            raise HTTPException(
                400, "'question', 'options' (a list) and 'recommended' are required"
            )
        try:
            return {"request_id": daemon.raise_decision(project_id, question, options, recommended)}
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except RequestError as exc:
            raise HTTPException(exc.status, str(exc)) from exc

    if dashboard_dir is not None:
        # Registered last (ADR-0012): Starlette matches routes in registration
        # order, so every `/api/...` route above still wins over this catch-all
        # mount at "/" -- only a request none of them matched (the dashboard's
        # own `index.html`, its `assets/*.js`/`*.css`) ever reaches it.
        # `html=True` serves `index.html` for `/`; the dashboard has no
        # client-side router of its own yet (plain `$state`-driven view
        # switching in `App.svelte`), so no further SPA-fallback route is
        # needed -- there is no second URL a browser refresh could land on.
        app.mount("/", StaticFiles(directory=dashboard_dir, html=True), name="dashboard")

    return app


def _self_origin(host: str, port: int) -> str:
    """The origin a browser sees navigating directly to this bind (ADR-0013) --
    always trusted in a non-loopback bind, in addition to `--allow-origin` and
    the loopback carve-out. Safe against DNS rebinding for the same reason the
    loopback carve-out already is: rebinding forges which *address* a request
    reaches, never the `Origin` header itself (derived from the page's own
    domain, the attacker's, not the rebound target) -- an exact match here can
    only happen from a browser actually pointed at this daemon on purpose.
    """
    return f"http://{host}:{port}"


class _FleetServer(uvicorn.Server):
    """uvicorn waits for in-flight requests when it shuts down, and a held hook (ADR-0040) is a
    request that waits for a person. Release those first, so Ctrl-C ends the daemon promptly."""

    def __init__(self, config: uvicorn.Config, on_shutdown: Callable[[], None]) -> None:
        super().__init__(config)
        self._on_shutdown = on_shutdown

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        self._on_shutdown()
        await super().shutdown(sockets)

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        """uvicorn re-sends a captured signal once it has shut down, so the default SIGTERM then
        ends the process before `cuttlefish serve`'s own cleanup (resident agents, the broker)
        runs: the agents were left running, orphaned. Forget SIGTERM so serve returns normally;
        SIGINT is still re-sent, and `_run_serve` ends on it as it always has."""
        with super().capture_signals():
            try:
                yield
            finally:
                self._captured_signals[:] = [
                    sig for sig in self._captured_signals if sig != signal.SIGTERM
                ]


def find_free_port(host: str, preferred: int, *, attempts: int = 20) -> int:
    """The first free port at or after `preferred` on `host` -- a plain
    `socket.bind` probe, pure stdlib (dev-playbook guidance: don't depend on
    `lsof`/`nc` being installed just to avoid a port collision).

    `cuttlefish serve` is meant to be a one-command entry point; on a personal
    machine already running several projects side by side, a hardcoded default
    port that just fails when it's taken is exactly the friction that guidance
    warns against -- the fix is trying the next port automatically and printing
    which one it actually landed on, not asking the operator to remember
    `--port` every time. A probe-then-release check is inherently racy (another
    process could grab the port in between) -- uvicorn's own bind is still what
    actually decides; this only picks a good first guess.
    """
    for candidate in range(preferred, preferred + attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind((host, candidate))
            except OSError:
                continue
            return candidate
    raise RuntimeError(f"no free port found in [{preferred}, {preferred + attempts}) on {host!r}")


async def run_daemon(
    daemon: FleetDaemon,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_FLEET_PORT,
    password: str | None = None,
    cors_origins: Collection[str] = (),
    dashboard_dir: Path | None = None,
    browse_roots: Sequence[Path] = (),
    token_file: Path | None = None,
    relay: RelaySettings | None = None,
    tailnet_name: str | None = None,
) -> None:
    """Serve `daemon`'s HTTP surface until cancelled (`cuttlefish serve`).

    Loopback `host` (the default): a static token, printed to stdout at start. With
    `token_file` (what `cuttlefish serve` passes, CUT-106) the token is read from that file,
    created with mode 0600 the first time, so a restart keeps it and an open dashboard
    carries on; without one, a fresh token per start, as `cuttlefish run --steerable` does.

    Non-loopback `host` (ADR-0011, KAN-1706): `password` (from
    `CUTTLEFISH_SERVE_PASSWORD`, the CLI's own job to read -- never accepted
    here as a plain argument) is required, and switches the whole daemon onto
    `cuttlefish.fleet.auth.SessionAuth` instead. Raises `ValueError` if `host` is
    non-loopback and `password` is missing, or if `password` is too weak
    (`SessionAuth`'s own `WeakPasswordError`) -- refusing to start rather than
    silently falling back to the loopback guard for a bind that isn't loopback.
    A browser navigating directly to `http://{host}:{port}` always works with
    no `--allow-origin` needed at all (`_self_origin`, ADR-0013) -- the
    recommended shape for `--tailscale` (this machine's own tailnet address,
    resolved by the CLI, not this function).

    `dashboard_dir` (ADR-0012, KAN-1707): the CLI's own job to resolve (an
    explicit `--dashboard-dir` or a silent, best-effort default) -- by the time
    it reaches here, non-`None` always means "serve this," so a directory with
    no `index.html` is a startup error, not a silent no-dashboard fallback.
    """
    if dashboard_dir is not None and not (dashboard_dir / "index.html").exists():
        raise ValueError(
            f"--dashboard-dir {dashboard_dir} has no index.html -- "
            "build it first (`make frontend-build` / `npm run build` in frontend/)"
        )
    if tailnet_name is not None:
        if not satay.control.is_loopback_host(host):
            raise ValueError(
                "behind `tailscale serve` the daemon must stay on loopback, or the page is "
                "reachable without the certificate (ADR-0041)"
            )
        if not password:
            raise ValueError(
                "--tailscale-https needs CUTTLEFISH_SERVE_PASSWORD: the page is reachable from "
                "the whole tailnet (ADR-0041)"
            )
    # Behind `tailscale serve` the port is in a command a person ran, so it is never moved.
    resolved_port = port if tailnet_name is not None else find_free_port(host, port)
    login: SessionAuth | None = None
    security: SecurityCheck
    dashboard_note = "  (serving the dashboard build too)" if dashboard_dir is not None else ""
    if tailnet_name is None and satay.control.is_loopback_host(host):
        satay.control.ensure_loopback_bind(host)
        token = (
            load_or_create_token(token_file)
            if token_file is not None
            else satay.control.generate_token()
        )
        security = satay.control.SecurityPolicy(token=token)
        # flush=True: a long-running daemon's stdout is commonly redirected to a
        # log file rather than a TTY, where Python fully buffers by default -- an
        # operator piping this to a file must still be able to read the token
        # immediately, not only once enough further output accumulates to flush.
        print(
            f"cuttlefish serve: http://{host}:{resolved_port}  {TOKEN_HEADER}: {token}"
            f"{dashboard_note}",
            flush=True,
        )
    else:
        if not password:
            raise ValueError(
                "binding a non-loopback host requires CUTTLEFISH_SERVE_PASSWORD "
                "(ADR-0011) -- refusing to expose the daemon with no real auth"
            )
        origins = {*cors_origins, _self_origin(host, resolved_port)}
        if tailnet_name is not None:
            # `tailscale serve` forwards the tailnet Host and the browser's https Origin (ADR-0013).
            # The session guard ignores Host, so the Origin is the one thing to allow.
            origins.add(f"https://{tailnet_name}")
        login = SessionAuth(password=password, allowed_origins=frozenset(origins))
        security = login
        print(
            f"cuttlefish serve: http://{host}:{resolved_port}  "
            f"(non-loopback -- POST /api/login with CUTTLEFISH_SERVE_PASSWORD, ADR-0011)"
            f"{dashboard_note}",
            flush=True,
        )
    _LOG.info("listening on http://%s:%s%s", host, resolved_port, dashboard_note)
    if _stepup_required():
        code = daemon.stepup.enrolment_code()
        if code is not None:
            print(
                "cuttlefish serve: no passkey yet, so the shell stays closed. To add one, open "
                f"the dashboard on an https page and enter this code: {code}",
                flush=True,
            )
    link = RelayLink.create(relay) if relay is not None else None
    if link is not None:
        security = link.wrap(security)
    app = create_app(
        daemon,
        security=security,
        login=login,
        cors_origins=cors_origins,
        dashboard_dir=dashboard_dir,
        folders=FolderBrowser(browse_roots or [Path.home()]),
        relay=link,
        hook_token=hook_files.hook_token(),
        manager_token=hook_files.manager_token(),
    )
    config = uvicorn.Config(
        app,
        host=host,
        port=resolved_port,
        log_level="warning",
        # A safety net: nothing the daemon serves should outlast a shutdown by long.
        timeout_graceful_shutdown=15,
    )
    server = _FleetServer(config, daemon.release_held_hooks)
    connector_task: asyncio.Task[None] | None = None
    if link is not None:
        connector_task = asyncio.create_task(link.connector(app).run())
        print(
            f"cuttlefish serve: relay {link.settings.url} (end-to-end encrypted). Pair a phone "
            "from the dashboard: Account menu, Devices.",
            flush=True,
        )
    hook_files.write_daemon_info(host, resolved_port)
    try:
        await server.serve()
    finally:
        hook_files.remove_daemon_info()
        if connector_task is not None:
            connector_task.cancel()
            await asyncio.gather(connector_task, return_exceptions=True)
        if link is not None:
            link.close()
