"""The schedule loop (CUT-245): a fake clock and a fake daemon, no tmux and no tasks."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from cuttlefish.episodic.events import ScheduleRan, ScheduleSkipped
from cuttlefish.fleet.precheck import PrecheckResult
from cuttlefish.fleet.scheduler import Scheduler
from cuttlefish.projects.schedules import ScheduleStore
from cuttlefish.projects.store import ProjectNotFoundError

T0 = datetime(2026, 5, 1, 8, 0, tzinfo=UTC)
PROJECT = SimpleNamespace(id="p1", name="alpha")


@dataclass
class FakeDaemon:
    state: str = "none"
    phase: str = "off"
    fail: Exception | None = None
    goals: list[str] = field(default_factory=list)
    stopped: int = 0
    events: list[Any] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.projects = SimpleNamespace(get=self._get)
        self.autopilot = SimpleNamespace(status=self._status)

    def _get(self, project_id: str) -> Any:
        if project_id != "p1":
            raise ProjectNotFoundError(project_id)
        return PROJECT

    async def _status(self, project: Any) -> dict[str, str]:
        return {"phase": self.phase}

    async def agent_session(self, project_id: str) -> Any:
        return SimpleNamespace(state=self.state)

    async def stop_agent_session(self, project_id: str) -> None:
        self.stopped += 1
        self.state = "stopped"

    async def give_goal(
        self, project_id: str, text: str, *, autopilot: Any, auto_approve_by: str = ""
    ) -> None:
        if self.fail:
            raise self.fail
        assert autopilot is not None  # a scheduled goal always has Autopilot's end and limits
        self.goals.append(text)
        self.auto_approved_by.append(auto_approve_by)
        self.state, self.phase = "running", "planning"

    auto_approved_by: list[str] = field(default_factory=list)
    manager_project: str | None = None
    check_in_result: str | None = None
    check_ins: list[str] = field(default_factory=list)

    async def check_in_manager(self, text: str) -> str | None:
        self.check_ins.append(text)
        return self.check_in_result

    def append_session_event(self, project: Any, payload: Any) -> None:
        self.events.append(payload)


class Rig:
    def __init__(
        self,
        tmp_path: Path,
        daemon: FakeDaemon,
        *,
        grace_minutes: int | None = None,
        precheck: str | None = None,
        verdict: PrecheckResult | None = None,
        auto_approve_plan: bool = False,
    ) -> None:
        verdict = verdict or PrecheckResult(True)
        self.now = T0
        self.store = ScheduleStore.open(tmp_path / "p.db")
        self.daemon = daemon
        self.prechecks: list[str] = []

        async def fake_precheck(command: str, project: Any) -> PrecheckResult:
            self.prechecks.append(command)
            return verdict

        self.scheduler = Scheduler(
            daemon,  # type: ignore[arg-type]
            self.store,
            clock=lambda: self.now,
            precheck=fake_precheck,
        )
        self.schedule = self.store.add(
            "p1",
            "Triage the issues",
            "every 1h",
            now=T0,
            grace_minutes=grace_minutes,
            precheck=precheck,
            auto_approve_plan=auto_approve_plan,
        )

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)

    def tick(self) -> None:
        asyncio.run(self.scheduler.tick())

    def last(self) -> str:
        return self.store.get(self.schedule.id).last_result or ""


def test_nothing_happens_before_it_is_due(tmp_path: Path) -> None:
    rig = Rig(tmp_path, FakeDaemon())
    rig.advance(minutes=59)
    rig.tick()
    assert rig.daemon.goals == [] and rig.daemon.events == []


def test_a_due_schedule_starts_the_goal_and_journals_it(tmp_path: Path) -> None:
    rig = Rig(tmp_path, FakeDaemon())
    rig.advance(hours=1)
    rig.tick()
    assert rig.daemon.goals == ["Triage the issues"]
    assert rig.daemon.events == [ScheduleRan(rig.schedule.id)]
    assert rig.last() == "started"
    rig.tick()  # the same moment again does nothing
    assert rig.daemon.goals == ["Triage the issues"]


def test_a_builder_on_its_previous_goal_is_never_interrupted(tmp_path: Path) -> None:
    for phase in ("planning", "awaiting_approval", "running", "paused", "off"):
        rig = Rig(tmp_path / phase, FakeDaemon(state="running", phase=phase))
        rig.advance(hours=1)
        rig.tick()
        assert rig.daemon.goals == [] and rig.daemon.stopped == 0
        [event] = rig.daemon.events
        assert isinstance(event, ScheduleSkipped) and "previous goal" in event.reason
        assert rig.last().startswith("skipped")
        # the next try is an hour on, not a retry storm
        assert rig.store.get(rig.schedule.id).next_due == rig.now + timedelta(hours=1)


def test_a_builder_whose_goal_ended_is_restarted_with_the_new_one(tmp_path: Path) -> None:
    rig = Rig(tmp_path, FakeDaemon(state="running", phase="done"))
    rig.advance(hours=1)
    rig.tick()
    assert rig.daemon.stopped == 1 and rig.daemon.goals == ["Triage the issues"]


def test_a_start_that_fails_is_a_journaled_skip(tmp_path: Path) -> None:
    rig = Rig(tmp_path, FakeDaemon(fail=RuntimeError("no backend on PATH")))
    rig.advance(hours=1)
    rig.tick()
    [event] = rig.daemon.events
    assert isinstance(event, ScheduleSkipped) and "no backend on PATH" in event.reason


def test_downtime_runs_a_missed_schedule_once(tmp_path: Path) -> None:
    rig = Rig(tmp_path, FakeDaemon())
    rig.advance(hours=30)  # thirty missed slots
    rig.tick()
    rig.tick()
    assert rig.daemon.goals == ["Triage the issues"]


def test_a_removed_project_and_a_disabled_schedule(tmp_path: Path) -> None:
    rig = Rig(tmp_path, FakeDaemon())
    gone = rig.store.add("gone", "x", "every 1h", now=T0)
    off = rig.store.add("p1", "y", "every 1h", now=T0)
    rig.store.set_enabled(off.id, False, now=T0)
    rig.advance(hours=1)
    rig.tick()
    assert rig.store.get(gone.id).last_result == "skipped: the project is no longer registered"
    assert rig.store.get(off.id).last_run is None
    assert rig.daemon.goals == ["Triage the issues"]


def test_the_loop_runs_and_cancels_cleanly(tmp_path: Path) -> None:
    async def scenario() -> None:
        rig = Rig(tmp_path, FakeDaemon())
        rig.scheduler._interval_s = 0.01
        rig.advance(hours=1)
        rig.scheduler.start()
        for _ in range(200):
            if rig.daemon.goals:
                break
            await asyncio.sleep(0.01)
        await rig.scheduler.close()
        assert rig.daemon.goals == ["Triage the issues"]
        assert rig.scheduler._task is None

    asyncio.run(scenario())


def test_a_schedule_on_the_manager_types_a_check_in_and_never_a_goal(tmp_path: Path) -> None:
    rig = Rig(tmp_path, FakeDaemon(manager_project="p1", state="running", phase="running"))
    rig.advance(hours=1)
    rig.tick()
    assert rig.daemon.check_ins == ["Triage the issues"] and rig.daemon.goals == []
    assert rig.daemon.events == [ScheduleRan(rig.schedule.id)] and rig.last() == "started"


def test_a_busy_manager_skips_the_check_in_and_journals_it(tmp_path: Path) -> None:
    rig = Rig(tmp_path, FakeDaemon(manager_project="p1", check_in_result="the manager is busy"))
    rig.advance(hours=1)
    rig.tick()
    [event] = rig.daemon.events
    assert isinstance(event, ScheduleSkipped) and event.reason == "the manager is busy"
    assert rig.last() == "skipped: the manager is busy"


def test_a_run_later_than_its_grace_is_skipped_and_journaled(tmp_path: Path) -> None:
    rig = Rig(tmp_path, FakeDaemon(), grace_minutes=30)
    rig.advance(hours=1, minutes=45)  # the daemon was down over the slot
    rig.tick()
    assert rig.daemon.goals == []
    [event] = rig.daemon.events
    assert isinstance(event, ScheduleSkipped)
    assert event.reason == "missed by 45 minutes, past the 30 minute grace"
    assert rig.last() == "skipped: missed by 45 minutes, past the 30 minute grace"
    # the next slot is an hour on from now: the missed one is not made up
    assert rig.store.get(rig.schedule.id).next_due == rig.now + timedelta(hours=1)


def test_a_run_inside_its_grace_still_starts(tmp_path: Path) -> None:
    rig = Rig(tmp_path, FakeDaemon(), grace_minutes=30)
    rig.advance(hours=1, minutes=20)
    rig.tick()
    assert rig.daemon.goals == ["Triage the issues"]


def test_without_a_grace_a_late_run_still_starts_once(tmp_path: Path) -> None:
    rig = Rig(tmp_path, FakeDaemon())
    rig.advance(hours=1, minutes=45)
    rig.tick()
    assert rig.daemon.goals == ["Triage the issues"]


def test_a_precheck_that_passes_lets_the_goal_start(tmp_path: Path) -> None:
    rig = Rig(tmp_path, FakeDaemon(), precheck="test -f ready")
    rig.advance(hours=1)
    rig.tick()
    assert rig.prechecks == ["test -f ready"]
    assert rig.daemon.goals == ["Triage the issues"] and rig.last() == "started"


def test_a_precheck_that_says_no_skips_with_its_own_wording(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        FakeDaemon(),
        precheck="test -f ready",
        verdict=PrecheckResult(False, "skipped by precheck: it exited 1"),
    )
    rig.advance(hours=1)
    rig.tick()
    assert rig.daemon.goals == []
    [event] = rig.daemon.events
    assert event == ScheduleSkipped(rig.schedule.id, "skipped by precheck: it exited 1")
    assert rig.last() == "skipped by precheck: it exited 1"  # no "skipped: skipped by"
    assert rig.store.get(rig.schedule.id).next_due == rig.now + timedelta(hours=1)


def test_no_precheck_is_run_when_none_is_set_or_the_run_is_already_skipped(tmp_path: Path) -> None:
    rig = Rig(tmp_path, FakeDaemon())
    rig.advance(hours=1)
    rig.tick()
    assert rig.prechecks == []
    late = Rig(tmp_path / "late", FakeDaemon(), grace_minutes=5, precheck="true")
    late.advance(hours=3)
    late.tick()
    assert late.prechecks == []  # too late: not worth running a command for


def test_the_check_runs_before_a_busy_builder_is_considered(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        FakeDaemon(state="running", phase="running"),
        precheck="x",
        verdict=PrecheckResult(False, "skipped by precheck: it exited 1"),
    )
    rig.advance(hours=1)
    rig.tick()
    assert rig.last().startswith("skipped by precheck")


def test_a_real_precheck_gates_each_tick_on_a_fake_clock(tmp_path: Path) -> None:
    """No stub: the real precheck runs in a real folder, and the clock is moved by hand."""
    root = tmp_path / "proj"
    root.mkdir()
    daemon = FakeDaemon()
    daemon.projects = SimpleNamespace(  # type: ignore[assignment]
        get=lambda _id: SimpleNamespace(
            id="p1", root=str(root), mode="auto", allow=(), presets=None, worker_id=None, name="a"
        )
    )
    store = ScheduleStore.open(tmp_path / "p.db")
    now = [T0]
    scheduler = Scheduler(daemon, store, clock=lambda: now[0])  # type: ignore[arg-type]
    schedule = store.add("p1", "Triage", "weekdays 09:00", now=T0, precheck="test -f ready.flag")

    now[0] = datetime(2026, 5, 1, 9, 0, tzinfo=UTC)  # Friday 09:00 UTC
    asyncio.run(scheduler.tick())
    assert daemon.goals == []  # the flag is not there: skipped
    assert store.get(schedule.id).last_result == "skipped by precheck: it exited 1"
    # the next weekday slot is Monday, not Saturday
    assert store.get(schedule.id).next_due == datetime(2026, 5, 4, 9, 0, tzinfo=UTC)

    (root / "ready.flag").write_text("x")
    now[0] = datetime(2026, 5, 4, 9, 0, tzinfo=UTC)
    asyncio.run(scheduler.tick())
    assert daemon.goals == ["Triage"] and store.get(schedule.id).last_result == "started"


def test_a_schedule_approves_its_own_plan_only_when_asked_to(tmp_path: Path) -> None:
    on = Rig(tmp_path / "on", FakeDaemon(), auto_approve_plan=True)
    on.advance(hours=1)
    on.tick()
    assert on.daemon.auto_approved_by == [on.schedule.id]
    off = Rig(tmp_path / "off", FakeDaemon())
    off.advance(hours=1)
    off.tick()
    assert off.daemon.auto_approved_by == [""]
