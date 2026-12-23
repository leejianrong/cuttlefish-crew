"""Integration: the daemon's agent session in tmux (CUT-95) -- the HTTP routes, and a second
daemon reattaching to, or relaunching, what the first left behind."""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import satay.control
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from cuttlefish.episodic.events import FolderTrustAnswered, KillSwitchPressed
from cuttlefish.fleet.daemon import FleetDaemon
from cuttlefish.fleet.server import TOKEN_HEADER, create_app
from cuttlefish.projects.store import ProjectStore
from cuttlefish.sessions import SessionManager, Tmux
from cuttlefish.sessions.tmux import session_name, shell_session_name
from soft_authenticator import ORIGIN
from soft_authenticator import enrol as _enrol
from soft_authenticator import ticket as _ticket

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed")


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.log = tmp_path / "launches.log"
        self.log.touch()
        tool = self.bin / "claude"
        tool.write_text(f'#!/bin/sh\necho "claude $@" >> {self.log}\nexec sleep 300\n')
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
        self.tmux = Tmux(tmp_path / "tmux.sock")
        self.store = ProjectStore.open(tmp_path / "projects.db")
        self.root = tmp_path / "alpha"
        self.root.mkdir()

    def daemon(self) -> FleetDaemon:
        """A fresh daemon over the same registry and tmux server, as after a restart."""
        manager = SessionManager(
            self.tmux,
            env_for=lambda _r, _b: {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.tmp)},
        )
        return FleetDaemon(self.store, sessions=manager, secrets_db=self.tmp / "secrets.db")

    def launches(self) -> list[str]:
        time.sleep(0.6)
        return self.log.read_text().splitlines()


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    r = Rig(tmp_path)
    yield r
    r.tmux._run("kill-server", check=False)
    r.store.close()


def _client(daemon: FleetDaemon) -> TestClient:
    app = create_app(daemon, security=satay.control.SecurityPolicy(token="t"))
    return TestClient(app, base_url="http://127.0.0.1", headers={TOKEN_HEADER: "t"})


def test_the_routes_start_report_and_stop_a_session(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    client = _client(rig.daemon())
    assert client.get(f"/api/projects/{project.id}/agent-session").json()["state"] == "none"
    started = client.post(f"/api/projects/{project.id}/agent-session/start", json={}).json()
    assert started["state"] == "running" and started["last_action"] == "started"
    assert started["backend"] == "claude-code"
    stopped = client.post(f"/api/projects/{project.id}/agent-session/stop").json()
    assert stopped["state"] == "stopped"
    assert client.get("/api/projects/nope/agent-session").status_code == 404


def test_a_backend_with_no_interactive_tool_is_a_409_naming_it(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root))
    client = _client(rig.daemon())
    response = client.post(
        f"/api/projects/{project.id}/agent-session/start", json={"backend": "bogus"}
    )
    assert response.status_code == 409
    assert "bogus" in response.json()["detail"]


async def test_a_restarted_daemon_reattaches_to_the_agent_it_left_running(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    first = await rig.daemon().start_agent_session(project.id)
    assert [x.split(" --append")[0] for x in rig.launches()] == [
        f"claude --session-id {first.session_id}"
    ]

    restored = await rig.daemon().reconcile_agent_sessions()  # a new daemon, same tmux server
    assert [(name, info.last_action) for name, info in restored] == [("alpha", "reattached")]  # type: ignore[union-attr]
    assert len(rig.launches()) == 1  # the agent was not touched


async def test_a_restarted_daemon_relaunches_with_resume_once_tmux_is_gone(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    first = await rig.daemon().start_agent_session(project.id)
    rig.tmux._run("kill-server")  # what a reboot does
    restored = await rig.daemon().reconcile_agent_sessions()
    info = restored[0][1]
    assert not isinstance(info, str) and info.last_action == "relaunched"
    assert rig.launches()[-1].startswith(f"claude --resume {first.session_id} ")


async def test_a_session_that_was_stopped_is_not_brought_back(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    daemon = rig.daemon()
    await daemon.start_agent_session(project.id)
    await daemon.stop_agent_session(project.id)
    assert await rig.daemon().reconcile_agent_sessions() == []
    assert (await rig.daemon().agent_session(project.id)).state == "stopped"


# -- the terminal websocket (CUT-96) ---------------------------------------------------------------


def _echoer(rig: Rig) -> None:
    """Make the fake `claude` an interactive thing a terminal can talk to."""
    tool = rig.bin / "claude"
    tool.write_text(
        f'#!/bin/sh\necho "claude $@" >> {rig.log}\necho READY\n'
        'while IFS= read -r line; do echo "pong: $line"; done\n'
    )


def _read_until(ws: Any, needle: bytes, tries: int = 60) -> bytes:
    seen = b""
    for _ in range(tries):
        message = ws.receive()
        if message.get("bytes"):
            seen += message["bytes"]
            if needle in seen:
                return seen
    raise AssertionError(f"never saw {needle!r}; got {seen[-200:]!r}")


def _wait_until_detached(rig: Rig, project_id: str, timeout: float = 10.0) -> None:
    # A project id names its agent's session; a session name (the shell's) is used as it is.
    name = project_id if project_id.startswith("cf-") else session_name(project_id)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        listed = rig.tmux._run("list-clients", "-t", f"={name}", check=False).stdout
        if not listed.strip():
            return
        time.sleep(0.05)
    raise AssertionError("the terminal's tmux client never detached")


def _connect(client: TestClient, path: str, **headers: str) -> Any:
    """A websocket as a loopback browser would open it (the test client's own host is not)."""
    return client.websocket_connect(path, headers={"host": "127.0.0.1", **headers})


def _auth(ws: Any, token: str = "t", **extra: Any) -> None:
    ws.send_text(json.dumps({"type": "auth", "token": token, **extra}))


def test_giving_a_goal_starts_the_builder_with_it_and_records_it(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    client = _client(rig.daemon())
    assert client.get(f"/api/projects/{project.id}/goal").json() == {"goal": None}
    given = client.post(f"/api/projects/{project.id}/goal", json={"text": "  Add a summary  "})
    assert given.status_code == 200
    body = given.json()
    assert body["goal"]["text"] == "Add a summary"
    assert body["session"]["state"] == "running" and body["session"]["last_action"] == "started"
    assert rig.launches()[0].endswith("Add a summary")
    assert client.get(f"/api/projects/{project.id}/goal").json()["goal"]["text"] == "Add a summary"


def test_a_goal_for_a_running_builder_is_refused_and_not_recorded(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    client = _client(rig.daemon())
    client.post(f"/api/projects/{project.id}/agent-session/start", json={})
    refused = client.post(f"/api/projects/{project.id}/goal", json={"text": "Another"})
    assert refused.status_code == 409 and "already running" in refused.json()["detail"]
    assert client.get(f"/api/projects/{project.id}/goal").json() == {"goal": None}


def test_a_goal_needs_text_and_a_known_project(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    client = _client(rig.daemon())
    assert client.post(f"/api/projects/{project.id}/goal", json={}).status_code == 400
    assert client.post(f"/api/projects/{project.id}/goal", json={"text": "   "}).status_code == 409
    assert client.post("/api/projects/nope/goal", json={"text": "x"}).status_code == 404


def _transcript_for(home: Path, root: Path, session_id: str, lines: list[dict[str, Any]]) -> Path:
    from cuttlefish.sessions.transcript import project_dir_name

    folder = home / ".claude" / "projects" / project_dir_name(str(root.resolve()))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{session_id}.jsonl"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    return path


def test_the_chat_is_read_from_the_claude_code_transcript(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(rig.tmp))
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    client = _client(rig.daemon())
    assert client.get(f"/api/projects/{project.id}/chat").json()["supported"] is False  # no session
    session = client.post(f"/api/projects/{project.id}/agent-session/start", json={}).json()
    waiting = client.get(f"/api/projects/{project.id}/chat").json()
    assert waiting["supported"] and waiting["waiting"] and waiting["items"] == []
    path = _transcript_for(
        rig.tmp,
        rig.root,
        session["session_id"],
        [
            {"type": "user", "uuid": "u1", "message": {"role": "user", "content": "Hello"}},
            {
                "type": "assistant",
                "uuid": "a1",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Hi"}]},
            },
        ],
    )
    first = client.get(f"/api/projects/{project.id}/chat").json()
    assert [i["text"] for i in first["items"]] == ["Hello", "Hi"]
    assert first["path"] == str(path) and first["session"] == "running"
    with path.open("a") as handle:
        handle.write(
            json.dumps(
                {"type": "user", "uuid": "u2", "message": {"role": "user", "content": "More"}}
            )
            + "\n"
        )
    more = client.get(f"/api/projects/{project.id}/chat", params={"after": first["cursor"]}).json()
    assert [i["text"] for i in more["items"]] == ["More"]
    assert client.get(f"/api/projects/{project.id}/chat", params={"after": -1}).status_code == 400
    assert client.get("/api/projects/nope/chat").status_code == 404


def test_the_chat_of_kopicode_is_read_from_its_events(rig: Rig) -> None:
    (rig.bin / "kopicode").write_text("#!/bin/sh\nexec sleep 300\n")
    (rig.bin / "kopicode").chmod(0o755)
    client, pid = _started(rig, backend="kopicode")
    assert client.get(f"/api/projects/{pid}/chat").json()["waiting"] is True  # no events yet
    folder = rig.root / ".kopicode" / "sessions" / "s1"
    folder.mkdir(parents=True)
    said = {"session_id": "s1", "seq": 2, "type": "UserMessage", "ts": "2026-10-22T10:00:00Z",
            "payload": {"text": {"inline": "Hello kopicode", "size": 14}}}  # fmt: skip
    (folder / "events.jsonl").write_text(json.dumps(said) + "\n")
    body = client.get(f"/api/projects/{pid}/chat").json()
    assert body["supported"] and [i["text"] for i in body["items"]] == ["Hello kopicode"]
    assert "activity" not in body  # no message box for it


def test_the_chat_of_codex_is_read_from_its_rollout(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    monkeypatch.setenv("HOME", str(rig.tmp))
    (rig.bin / "codex").write_text("#!/bin/sh\nexec sleep 300\n")
    (rig.bin / "codex").chmod(0o755)
    client, pid = _started(rig, backend="codex")
    assert client.get(f"/api/projects/{pid}/chat").json()["waiting"] is True  # no rollout yet
    folder = rig.tmp / ".codex" / "sessions" / datetime.now(UTC).strftime("%Y/%m/%d")
    folder.mkdir(parents=True)
    meta = {"type": "session_meta", "payload": {"cwd": str(rig.root.resolve())}}
    item = {"type": "UserMessage", "id": "u1", "content": [{"type": "text", "text": "Hello codex"}]}
    said = {"type": "event_msg", "payload": {"type": "item_completed", "item": item}}
    path = folder / "rollout-x.jsonl"
    path.write_text(json.dumps(meta) + "\n" + json.dumps(said) + "\n")
    body = client.get(f"/api/projects/{pid}/chat").json()
    assert body["supported"] and [i["text"] for i in body["items"]] == ["Hello codex"]
    again = client.get(f"/api/projects/{pid}/chat", params={"after": body["cursor"]}).json()
    assert again["items"] == [] and not again["reset"]


# -- typing into the session from the chat box (CUT-173) -----------------------------


def _raw_reader(rig: Rig, *, banner: str = "") -> Path:
    """Make the fake `claude` a terminal program that asks for bracketed paste, reads raw bytes and
    logs each one it gets. Returns the log. `banner` is printed first (a dialog, say)."""
    log = rig.tmp / "keys.log"
    tool = rig.bin / "claude"
    tool.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys, termios, tty\n"
        f"sys.stdout.write({banner!r} + '\\x1b[?2004h'); sys.stdout.flush()\n"
        "tty.setraw(0)\n"
        f"out = open({str(log)!r}, 'ab', buffering=0)\n"
        "while True:\n"
        "    data = os.read(0, 4096)\n"
        "    if not data: break\n"
        "    out.write(data)\n"
    )
    tool.chmod(0o755)
    return log


def _bytes_seen(log: Path, needle: bytes, seconds: float = 6.0) -> bytes:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if log.exists() and needle in log.read_bytes():
            return log.read_bytes()
        time.sleep(0.05)
    raise AssertionError(f"never saw {needle!r}; got {log.read_bytes() if log.exists() else b''!r}")


def _started(rig: Rig, backend: str = "claude-code") -> tuple[TestClient, str]:
    project = rig.store.register(name="alpha", root=str(rig.root), backend=backend)
    client = _client(rig.daemon())
    client.post(f"/api/projects/{project.id}/agent-session/start", json={})
    time.sleep(0.8)  # the tool has to be up and have asked for bracketed paste
    return client, project.id


def test_a_chat_message_is_pasted_as_one_bracketed_block_and_then_sent(rig: Rig) -> None:
    log = _raw_reader(rig)
    client, pid = _started(rig)
    sent = client.post(f"/api/projects/{pid}/chat", json={"text": "line one\nline two"})
    assert sent.status_code == 200 and sent.json()["sent"] in ("delivered", "queued")
    seen = _bytes_seen(log, b"\r")
    # One paste with both lines inside the markers (so the newline is not an Enter), then Enter.
    assert seen == b"\x1b[200~line one\nline two\x1b[201~\r"


def test_escape_sequences_in_a_message_cannot_break_out_of_the_paste(rig: Rig) -> None:
    log = _raw_reader(rig)
    client, pid = _started(rig)
    client.post(f"/api/projects/{pid}/chat", json={"text": "a\x1b[201~y\x1b[200~b"})
    seen = _bytes_seen(log, b"\r")
    assert seen == b"\x1b[200~a[201~y[200~b\x1b[201~\r"


def test_nothing_is_typed_while_a_dialog_is_on_the_screen(rig: Rig) -> None:
    banner = "Do you want to proceed?\\r\\n\u276f 1. Yes\\r\\n  2. No\\r\\n"
    log = _raw_reader(rig, banner=banner)
    client, pid = _started(rig)
    refused = client.post(f"/api/projects/{pid}/chat", json={"text": "hello"})
    assert refused.status_code == 409 and "waiting on a permission" in refused.json()["detail"]
    time.sleep(0.5)
    assert not log.exists() or log.read_bytes() == b""


def test_a_message_needs_a_running_claude_code_session(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    client = _client(rig.daemon())
    path = f"/api/projects/{project.id}/chat"
    assert client.post(path, json={"text": "hi"}).status_code == 409  # not running
    assert client.post(path, json={}).status_code == 400
    assert client.post("/api/projects/nope/chat", json={"text": "hi"}).status_code == 404
    started = _started(rig)
    assert started[0].post(path, json={"text": "   "}).status_code == 409  # nothing to say


def test_a_codex_builder_is_told_the_chat_input_is_not_wired_in_yet(rig: Rig) -> None:
    (rig.bin / "codex").write_text("#!/bin/sh\nexec sleep 300\n")
    (rig.bin / "codex").chmod(0o755)
    client, pid = _started(rig, backend="codex")
    refused = client.post(f"/api/projects/{pid}/chat", json={"text": "hi"})
    assert (
        refused.status_code == 409 and "only wired in for Claude Code" in refused.json()["detail"]
    )


def test_the_chat_reports_what_the_session_is_doing(rig: Rig) -> None:
    _raw_reader(rig)
    client, pid = _started(rig)
    body = client.get(f"/api/projects/{pid}/chat").json()
    assert body["activity"]["state"] == "unknown"  # no hook has fired yet


def test_a_goal_with_autopilot_tells_the_builder_to_plan_first_and_waits_for_approval(
    rig: Rig,
) -> None:
    log = _raw_reader(rig)
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    # One portal for the whole test: the journal's sqlite connection belongs to the loop thread that
    # opened it, as it does in the daemon (a client with no `with` starts a thread per request).
    with _client(rig.daemon()) as client:
        _autopilot_flow(rig, client, project.id, log)


def _autopilot_flow(rig: Rig, client: TestClient, project_id: str, log: Path) -> None:
    path = f"/api/projects/{project_id}"
    assert client.get(f"{path}/autopilot").json()["phase"] == "off"
    given = client.post(f"{path}/goal", json={"text": "Build it", "autopilot": {"hours": 2}})
    assert given.status_code == 200
    time.sleep(0.8)
    state = client.get(f"{path}/autopilot").json()
    assert state["phase"] == "planning" and state["limits"]["hours"] == 2
    assert state["goal"] == "Build it" and state["plan"] is None
    refused = client.post(f"{path}/autopilot/approve")
    assert refused.status_code == 409 and "not written a checklist" in refused.json()["detail"]
    plan = rig.root / ".cuttlefish" / "artifacts" / "plan.md"
    plan.parent.mkdir(parents=True)
    plan.write_text("- [x] one\n- [ ] two\n")
    approved = client.post(f"{path}/autopilot/approve")
    assert approved.status_code == 200 and approved.json()["phase"] == "running"
    assert approved.json()["plan"] == {
        "steps": [{"text": "one", "done": True}, {"text": "two", "done": False}],
        "done": 1,
        "total": 2,
    }
    assert b"The plan is approved" in _bytes_seen(log, b"approved")
    assert client.post(f"{path}/autopilot/pause").json()["phase"] == "paused"
    assert client.post(f"{path}/autopilot/stop").json()["phase"] == "stopped"
    assert client.post(f"{path}/autopilot/dance").status_code == 409


def test_autopilot_limits_are_checked_and_the_plan_instruction_reaches_claude(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    client = _client(rig.daemon())
    path = f"/api/projects/{project.id}/goal"
    for bad in ("yes", {"hours": -1}, {"tokens": "lots"}, {"nudges": 0}, [1]):
        assert client.post(path, json={"text": "x", "autopilot": bad}).status_code == 400
    assert client.post(path, json={"text": "Build it", "autopilot": True}).status_code == 200
    assert "Plan first" in rig.launches()[0]


def test_a_goal_without_autopilot_does_not_ask_for_a_plan(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    client = _client(rig.daemon())
    client.post(f"/api/projects/{project.id}/goal", json={"text": "Just do it"})
    assert "Plan first" not in rig.launches()[0]
    assert client.get(f"/api/projects/{project.id}/autopilot").json()["phase"] == "off"


def test_the_overview_gathers_the_goal_the_timeline_and_a_digest(rig: Rig) -> None:
    import subprocess

    who = {"NAME": "t", "EMAIL": "t@e.co"}
    env = {
        f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER") for key, value in who.items()
    }
    env |= {"PATH": "/usr/bin:/bin", "HOME": str(rig.tmp)}
    for args in (["init", "-q", "-b", "feat/x"], ["add", "."], ["commit", "-q", "-m", "first"]):
        (rig.root / "a.txt").write_text("a")
        subprocess.run(
            ["git", "-C", str(rig.root), *args], check=True, env=env, capture_output=True
        )
    art = rig.root / ".cuttlefish" / "artifacts"
    art.mkdir(parents=True)
    (art / "chart.png").write_bytes(b"\x89PNG")
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    client = _client(rig.daemon())
    path = f"/api/projects/{project.id}/overview"
    body = client.get(path, params={"since": "2000-01-01T00:00:00Z"}).json()
    assert body["branch"] == "feat/x" and body["autopilot"]["phase"] == "off"
    texts = [e["text"] for e in body["timeline"]]
    assert "Commit: first" in texts and "Produced an image: chart.png" in texts
    assert "1 commit on feat/x." in body["digest"]
    quiet = client.get(path, params={"since": "2999-01-01T00:00:00Z"}).json()
    assert quiet["digest"] == [] and len(quiet["timeline"]) == len(texts)  # the timeline is not cut
    assert client.get(path).status_code == 200  # a day back, when the page remembers nothing
    for bad in ("yesterday", "2026-10-22", "2026-10-22T09:00:00+02:00"):
        assert client.get(path, params={"since": bad}).status_code == 400
    assert client.get("/api/projects/nope/overview").status_code == 404


def test_the_overview_reads_the_goals_worktree_when_it_has_one(rig: Rig) -> None:
    import json
    import subprocess

    tree = rig.tmp / "wt"
    art = tree / ".cuttlefish" / "artifacts"
    art.mkdir(parents=True)
    (art / "chart.png").write_bytes(b"\x89PNG")
    who = {"NAME": "t", "EMAIL": "t@e.co"}
    git_vars = {
        f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER") for key, value in who.items()
    }
    git_vars |= {"PATH": "/usr/bin:/bin", "HOME": str(rig.tmp)}
    (tree / "a.txt").write_text("a")
    for args in (["init", "-q", "-b", "cuttlefish/g"], ["add", "."], ["commit", "-q", "-m", "one"]):
        subprocess.run(
            ["git", "-C", str(tree), *args], check=True, env=git_vars, capture_output=True
        )
    (rig.root / ".cuttlefish").mkdir(exist_ok=True)
    (rig.root / ".cuttlefish" / "goal.json").write_text(
        json.dumps({"text": "Build it", "worktree": str(tree)})
    )
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    client = _client(rig.daemon())
    body = client.get(
        f"/api/projects/{project.id}/overview", params={"since": "2000-01-01T00:00:00Z"}
    ).json()
    texts = [e["text"] for e in body["timeline"]]
    assert body["branch"] == "cuttlefish/g"
    assert "Commit: one" in texts and "Produced an image: chart.png" in texts


def test_the_digest_route_serves_the_allowlisted_digest(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    client = _client(rig.daemon())
    body = client.get(f"/api/projects/{project.id}/digest").json()
    assert body["project_id"] == project.id and body["status"] == "idle"
    assert set(body) == {
        "project_id", "name", "status", "roles", "autopilot", "goal", "last_events",
        "blockers", "pending_count", "pending", "spend",
    }  # fmt: skip
    assert client.get("/api/projects/nope/digest").status_code == 404


def test_the_terminal_needs_the_token_first(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    client = _client(rig.daemon())
    with _connect(client, f"/api/projects/{project.id}/terminal") as ws:
        _auth(ws, token="wrong")
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
        assert closed.value.code == 4401
    with _connect(client, f"/api/projects/{project.id}/terminal") as ws:
        ws.send_text("hello")
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
        assert closed.value.code == 4400


def test_a_foreign_origin_is_refused_even_with_the_right_token(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    client = _client(rig.daemon())
    with _connect(
        client, f"/api/projects/{project.id}/terminal", origin="https://evil.example"
    ) as ws:
        _auth(ws)
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
        assert closed.value.code == 4401


def test_a_project_with_no_running_session_says_so_and_is_not_started(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    daemon = rig.daemon()
    client = _client(daemon)
    with _connect(client, f"/api/projects/{project.id}/terminal") as ws:
        _auth(ws)
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
        assert closed.value.code == 4404 and "start it from the Overview" in closed.value.reason
    assert client.get(f"/api/projects/{project.id}/agent-session").json()["state"] == "none"
    with _connect(client, "/api/projects/nope/terminal") as ws:
        _auth(ws)
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
        assert closed.value.code == 4404


def test_a_shell_terminal_needs_no_agent_session_and_is_the_same_route(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    daemon = rig.daemon()
    client = _client(daemon)
    ticket = _ticket(client, _enrol(client, daemon))
    with _connect(client, f"/api/projects/{project.id}/terminal") as ws:
        _auth(ws, kind="shell", ticket=ticket, size={"cols": 100, "rows": 30})
        assert json.loads(ws.receive_text()) == {"type": "ready"}
        # Type once the shell has drawn its prompt: bytes sent while it starts can be dropped.
        _read_until(ws, b"$ ")
        ws.send_bytes(b"echo shell-$((6*7))\r")
        _read_until(ws, b"shell-42")
        ws.close(1000)
        _wait_until_detached(rig, shell_session_name(project.id))
    # No agent was started for it, and closing the view left the shell running.
    assert client.get(f"/api/projects/{project.id}/agent-session").json()["state"] == "none"
    assert rig.tmux.has_session(shell_session_name(project.id))


def test_a_terminal_kind_that_is_not_known_is_refused(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    client = _client(rig.daemon())
    with _connect(client, f"/api/projects/{project.id}/terminal") as ws:
        _auth(ws, kind="root")
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
        assert closed.value.code == 4404 and "no terminal called" in closed.value.reason


def test_typing_in_the_terminal_reaches_the_agent_and_its_output_comes_back(rig: Rig) -> None:
    _echoer(rig)
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    client = _client(rig.daemon())
    client.post(f"/api/projects/{project.id}/agent-session/start", json={})
    with _connect(client, f"/api/projects/{project.id}/terminal") as ws:
        _auth(ws, size={"cols": 100, "rows": 30})
        assert json.loads(ws.receive_text()) == {"type": "ready"}
        _read_until(ws, b"READY")
        ws.send_text(json.dumps({"type": "resize", "cols": 80, "rows": 24}))
        ws.send_bytes(b"over the wire\r")
        _read_until(ws, b"pong: over the wire")
        # Leave the view and wait for the daemon to finish detaching. The test client cancels the
        # app the moment its `with` block ends, without waiting for the handler's cleanup, so a
        # handler still waiting for tmux's client to go made the exit fail now and then (CUT-125).
        ws.close(1000)
        _wait_until_detached(rig, project.id)
    # closing the view left the agent running
    assert client.get(f"/api/projects/{project.id}/agent-session").json()["state"] == "running"


def test_a_project_with_a_terminal_command_runs_it_and_the_terminal_attaches(rig: Rig) -> None:
    """CUT-233 / ADR-0047: the command is set over the API, started like any session, reported
    with no status integration, attached by the Terminal, and refuses a goal."""
    project = rig.store.register(name="alpha", root=str(rig.root))
    client = _client(rig.daemon())
    path = f"/api/projects/{project.id}"
    command = f"echo hello-tool >> {rig.log}; echo TOOLREADY; exec sleep 300"
    set_ = client.patch(f"{path}/terminal-command", json={"terminal_command": command})
    assert set_.status_code == 200 and set_.json()["terminal_command"] == command
    started = client.post(f"{path}/agent-session/start", json={}).json()
    assert started["state"] == "running" and started["backend"] == "terminal"
    assert started["asks"] == "none"
    assert rig.launches() == ["hello-tool"]
    with _connect(client, f"{path}/terminal") as ws:
        _auth(ws, cols=80, rows=24)
        assert b"TOOLREADY" in _read_until(ws, b"TOOLREADY")
        # As in the other terminal tests: the test client cancels the app when its `with` ends, so
        # wait for the handler's tmux client to detach first (CUT-125, CUT-252).
        ws.close(1000)
        _wait_until_detached(rig, project.id)
    goal = client.post(f"{path}/goal", json={"text": "do a thing"})
    assert goal.status_code == 409 and "terminal command" in goal.json()["detail"]
    cleared = client.patch(f"{path}/terminal-command", json={"terminal_command": None})
    assert cleared.json()["terminal_command"] is None
    blank = client.patch(f"{path}/terminal-command", json={"terminal_command": " "})
    assert blank.status_code == 400


def _repo(root: Path) -> None:
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "first"]):
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
            cwd=root,
            check=True,
            capture_output=True,
        )


def _out(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=True
    ).stdout


def test_a_goal_runs_in_its_own_worktree_only_when_the_project_opts_in(rig: Rig) -> None:
    """CUT-238 / ADR-0048: off by default, the builder runs in the checkout; on, in a worktree
    under the project's own .cuttlefish folder, on a new branch the goal record names."""
    _repo(rig.root)
    (rig.bin / "claude").write_text(f"#!/bin/sh\npwd >> {rig.log}\nexec sleep 300\n")
    project = rig.store.register(name="alpha", root=str(rig.root))
    client = _client(rig.daemon())
    path = f"/api/projects/{project.id}"
    plain = client.post(f"{path}/goal", json={"text": "Add a summary", "backend": "claude-code"})
    assert plain.status_code == 200 and "branch" not in plain.json()["goal"]
    assert rig.launches() == [str(rig.root.resolve())]
    client.post(f"{path}/agent-session/stop")

    on = client.patch(f"{path}/worktree-per-goal", json={"worktree_per_goal": True})
    assert on.json()["worktree_per_goal"] is True
    assert client.patch(f"{path}/worktree-per-goal", json={}).status_code == 400
    given = client.post(f"{path}/goal", json={"text": "Add a summary!", "backend": "claude-code"})
    goal = given.json()["goal"]
    assert goal["branch"].startswith("cuttlefish/add-a-summary-")
    assert goal["worktree"].startswith(str(rig.root / ".cuttlefish" / "worktrees"))
    assert rig.launches()[-1] == str(Path(goal["worktree"]).resolve())
    assert client.get(f"{path}/goal").json()["goal"]["branch"] == goal["branch"]
    assert goal["branch"] in _out(rig.root, "branch", "--list")
    assert _out(rig.root, "status", "--porcelain") == ""  # not an untracked folder


_FAKE_TRUST_CLAUDE = r"""#!/bin/sh
# Claude Code's trust dialog (cursor on "No, exit"), then raw keys: Down moves to Yes, Enter logs
# "trusted" on Yes and "exited" on No.
show() {
  printf '\033[2J\033[H'
  printf ' Accessing workspace:\n %s\n Quick safety check: Is this a project' "$PWD"
  printf ' you created or one you trust?\n'
  if [ "$1" = yes ]; then printf '   No, exit\n > Yes, I trust this folder\n'
  else printf ' > No, exit\n   Yes, I trust this folder\n'; fi
  printf ' Enter to confirm - Esc to cancel\n'
}
stty -icanon -echo
at=no
show no
while :; do
  key=$(dd bs=1 count=1 2>/dev/null | od -An -c | tr -d ' ')
  case "$key" in
    B) at=yes; show yes ;;
    '\r'|'\n') if [ $at = yes ]; then echo trusted >> LOG; else echo exited >> LOG; fi
               exec sleep 300 ;;
  esac
done
"""


def test_a_claude_goal_worktree_is_trusted_and_the_decision_journaled(rig: Rig) -> None:
    """CUT-182: Claude Code's trust dialog for the worktree cuttlefish made is answered "Yes",
    so an unattended run is not stopped by it; the answer is in the journal."""
    _repo(rig.root)
    (rig.bin / "claude").write_text(_FAKE_TRUST_CLAUDE.replace("LOG", str(rig.log)))
    project = rig.store.register(name="alpha", root=str(rig.root), mode="auto")
    daemon = rig.daemon()
    path = f"/api/projects/{project.id}"
    with _client(daemon) as client:  # the daemon's loop must outlive the request
        goal = client.post(f"{path}/goal", json={"text": "Add a summary", "backend": "claude-code"})
        folder = goal.json()["goal"]["worktree"]
        for _ in range(100):
            events = [e.payload for e in daemon.session_events(project)]
            if any(isinstance(e, FolderTrustAnswered) and e.folder == folder for e in events):
                break
            time.sleep(0.1)
        else:
            pytest.fail("the trust answer was never journaled")
    assert rig.log.read_text().split() == ["trusted"]


def test_a_goal_worktree_gets_only_what_the_project_lists(rig: Rig) -> None:
    """CUT-296: nothing is shared by default; listed ignored paths are linked and copied, a secret
    or a path outside the project is refused when it is set, and the goal says what it got."""
    _repo(rig.root)
    (rig.root / ".gitignore").write_text("node_modules/\n.env\nlocal.json\n")
    _out(rig.root, "add", ".gitignore")
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "ignore"],
        cwd=rig.root,
        check=True,
        capture_output=True,
    )
    (rig.root / "node_modules").mkdir()
    (rig.root / "node_modules" / "dep.js").write_text("1")
    (rig.root / "local.json").write_text("{}")
    (rig.root / ".env").write_text("KEY=real")
    (rig.bin / "claude").write_text(f"#!/bin/sh\npwd >> {rig.log}\nexec sleep 300\n")
    project = rig.store.register(name="alpha", root=str(rig.root))
    client = _client(rig.daemon())
    path = f"/api/projects/{project.id}"
    client.patch(f"{path}/worktree-per-goal", json={"worktree_per_goal": True})

    first = client.post(f"{path}/goal", json={"text": "One", "backend": "claude-code"}).json()
    assert "shared" not in first["goal"]  # nothing listed: nothing shared
    assert not (Path(first["goal"]["worktree"]) / "node_modules").exists()
    client.post(f"{path}/agent-session/stop")

    for bad in (
        {"files": [".env"]},
        {"dirs": ["../x"]},
        {"dirs": ["/etc"]},
        {"dirs": "node_modules"},
    ):
        assert client.patch(f"{path}/worktree-share", json=bad).status_code == 400
    ok = client.patch(
        f"{path}/worktree-share", json={"dirs": ["node_modules"], "files": ["local.json"]}
    )
    assert ok.json()["worktree_share"] == {"dirs": ["node_modules"], "files": ["local.json"]}

    second = client.post(f"{path}/goal", json={"text": "Two", "backend": "claude-code"}).json()
    tree = Path(second["goal"]["worktree"])
    assert second["goal"]["shared"] == {
        "linked": ["node_modules"],
        "copied": ["local.json"],
        "skipped": [],
    }
    assert (tree / "node_modules").is_symlink() and (tree / "local.json").read_text() == "{}"
    assert not (tree / ".env").exists()
    assert _out(tree, "status", "--porcelain") == ""


def test_a_worktree_goal_in_a_folder_that_is_not_a_repository_is_refused(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root))
    client = _client(rig.daemon())
    path = f"/api/projects/{project.id}"
    client.patch(f"{path}/worktree-per-goal", json={"worktree_per_goal": True})
    refused = client.post(f"{path}/goal", json={"text": "x", "backend": "claude-code"})
    assert refused.status_code == 409 and "worktree" in refused.json()["detail"]
    assert client.get(f"{path}/agent-session").json()["state"] == "none"


# -- the manager's own session (CUT-137, ADR-0052) -------------------------------------------------


async def test_the_manager_session_has_its_tools_and_survives_a_restart(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(rig.tmp))
    daemon = rig.daemon()
    manager = daemon.adopt_manager("claude-code")
    assert manager is not None and daemon.manager_project == manager.id
    first = await daemon.start_agent_session(manager.id)
    assert "--mcp-config" in rig.launches()[0] and "--disallowedTools" in rig.launches()[0]
    assert "--strict-mcp-config" in rig.launches()[0]  # not the person's claude.ai connectors
    assert "cuttlefish-manager" in (Path(manager.root) / ".cuttlefish/manager-mcp.json").read_text()
    assert "mcp --manager" not in (Path(manager.root) / "CLAUDE.md").read_text()  # tools, not shell

    rig.tmux._run("kill-server")  # a reboot, then a new daemon that is told nothing
    restarted = rig.daemon()
    assert restarted.adopt_manager() is not None  # found by its root, no flag needed
    restored = await restarted.reconcile_agent_sessions()
    info = restored[0][1]
    assert not isinstance(info, str) and info.last_action == "relaunched"
    assert rig.launches()[-1].startswith(f"claude --resume {first.session_id} ")
    assert "--mcp-config" in rig.launches()[-1]
    with pytest.raises(Exception, match="own session"):
        restarted.check_manager_may_touch(manager.id)


def test_there_is_no_manager_until_one_is_asked_for(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(rig.tmp))
    assert rig.daemon().adopt_manager() is None


def test_kopicode_cannot_be_the_manager_yet(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(rig.tmp))
    with pytest.raises(Exception, match="no MCP client"):
        rig.daemon().adopt_manager("kopicode")


def test_the_kill_switch_stops_every_running_builder_within_ten_seconds_and_journals_it(
    rig: Rig,
) -> None:
    """CUT-186: one press stops every project's builder session; the journal says it was pressed,
    and an idle project is not written to."""
    alpha = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    other = rig.tmp / "beta"
    other.mkdir()
    beta = rig.store.register(name="beta", root=str(other), backend="claude-code")
    idle = rig.tmp / "gamma"
    idle.mkdir()
    gamma = rig.store.register(name="gamma", root=str(idle), backend="claude-code")
    daemon = rig.daemon()
    client = _client(daemon)
    for project in (alpha, beta):
        client.post(f"/api/projects/{project.id}/agent-session/start", json={})
    started = time.monotonic()
    done = client.post("/api/kill-all")
    assert done.status_code == 200 and time.monotonic() - started < 10
    assert set(done.json()["stopped"]) == {alpha.id, beta.id}
    for project in (alpha, beta):
        assert client.get(f"/api/projects/{project.id}/agent-session").json()["state"] != "running"
        events = daemon.session_events(project)
        assert [e.payload.scope for e in events if isinstance(e.payload, KillSwitchPressed)] == [
            "all"
        ]
    assert not any(isinstance(e.payload, KillSwitchPressed) for e in daemon.session_events(gamma))
    # one project's own button journals even when nothing was running there
    pressed = client.post(f"/api/projects/{gamma.id}/kill")
    assert pressed.json() == {"stopped": []}
    assert client.post("/api/projects/nope/kill").status_code == 404


def test_an_auto_project_runs_every_goal_in_a_worktree_without_opting_in(rig: Rig) -> None:
    """CUT-183: Auto is unattended, so its goals are always on their own branch."""
    _repo(rig.root)
    (rig.bin / "claude").write_text(f"#!/bin/sh\npwd >> {rig.log}\nexec sleep 300\n")
    project = rig.store.register(name="alpha", root=str(rig.root))
    rig.store.update_mode(project.id, "auto")
    client = _client(rig.daemon())
    goal = client.post(
        f"/api/projects/{project.id}/goal", json={"text": "Tidy up", "backend": "claude-code"}
    ).json()["goal"]
    assert goal["branch"].startswith("cuttlefish/tidy-up-")
    assert rig.launches()[-1] == str(Path(goal["worktree"]).resolve())


def test_a_shell_closes_when_idle_and_says_why(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUTTLEFISH_SHELL_IDLE_S", "1")
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    daemon = rig.daemon()
    client = _client(daemon)
    ticket = _ticket(client, _enrol(client, daemon))
    with _connect(client, f"/api/projects/{project.id}/terminal") as ws:
        _auth(ws, kind="shell", ticket=ticket)
        assert json.loads(ws.receive_text()) == {"type": "ready"}
        reason = _read_until_closed(ws)
    assert reason == ("idle", 4408)


def test_an_idle_shell_warns_first_and_keep_open_resets_the_clock(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CUT-399: a warning before the idle close; a ``keepalive`` buys another full idle period."""
    monkeypatch.setenv("CUTTLEFISH_SHELL_IDLE_S", "4")
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    daemon = rig.daemon()
    client = _client(daemon)
    ticket = _ticket(client, _enrol(client, daemon))
    with _connect(client, f"/api/projects/{project.id}/terminal") as ws:
        _auth(ws, kind="shell", ticket=ticket)
        assert json.loads(ws.receive_text()) == {"type": "ready"}
        assert _next_text(ws) == {"type": "warning", "seconds": 2}
        ws.send_text(json.dumps({"type": "keepalive"}))
        assert _next_text(ws) == {"type": "warning", "seconds": 2}
        assert _read_until_closed(ws) == ("idle", 4408)


def test_a_shell_closes_at_the_cap_even_when_typing(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CUTTLEFISH_SHELL_MAX_S", "2")
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    daemon = rig.daemon()
    client = _client(daemon)
    ticket = _ticket(client, _enrol(client, daemon))
    with _connect(client, f"/api/projects/{project.id}/terminal") as ws:
        _auth(ws, kind="shell", ticket=ticket)
        assert json.loads(ws.receive_text()) == {"type": "ready"}
        reason = _read_until_closed(ws, keep_typing=True)
    assert reason == ("cap", 4408)


def test_an_open_shell_is_listed_and_the_owner_can_kill_it(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    daemon = rig.daemon()
    client = _client(daemon)
    ticket = _ticket(client, _enrol(client, daemon))
    assert client.get("/api/shells").json() == {"shells": []}
    with _connect(client, f"/api/projects/{project.id}/terminal") as ws:
        _auth(ws, kind="shell", ticket=ticket)
        assert json.loads(ws.receive_text()) == {"type": "ready"}
        (shell,) = client.get("/api/shells").json()["shells"]
        assert shell["project_id"] == project.id and shell["project"] == "alpha"
        assert shell["device"] == "local"
        assert client.post("/api/shells/nope/kill").status_code == 404
        assert client.post(f"/api/shells/{shell['id']}/kill").json() == {"killed": shell["id"]}
        assert _read_until_closed(ws) == ("killed", 4408)
    assert client.get("/api/shells").json() == {"shells": []}


def _next_text(ws: Any) -> dict[str, Any]:
    """The next JSON control message, skipping the shell's own output."""
    while True:
        message = ws.receive()
        if message.get("text"):
            return dict(json.loads(message["text"]))


def _read_until_closed(ws: Any, keep_typing: bool = False) -> tuple[str, int]:
    said = ""
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            if keep_typing:
                ws.send_bytes(b" ")
            message = ws.receive()
        except WebSocketDisconnect as closed:
            return said, closed.code
        if message["type"] == "websocket.close":
            return said, message["code"]
        if message.get("text") and "closed" in message["text"]:
            said = json.loads(message["text"])["reason"]
    raise AssertionError("the shell never closed")


def test_a_shell_needs_a_fresh_passkey_ticket_and_each_ticket_works_once(rig: Rig) -> None:
    project = rig.store.register(name="alpha", root=str(rig.root), backend="claude-code")
    daemon = rig.daemon()
    client = _client(daemon)
    path = f"/api/projects/{project.id}/terminal"

    def refused(**extra: Any) -> int:
        with _connect(client, path) as ws:
            _auth(ws, kind="shell", **extra)
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_text()
        return int(closed.value.code)

    assert refused() == 4403  # no passkey, no ticket
    key = _enrol(client, daemon)
    assert refused() == 4403 and refused(ticket="made-up") == 4403
    ticket = _ticket(client, key)
    with _connect(client, path) as ws:
        _auth(ws, kind="shell", ticket=ticket)
        assert json.loads(ws.receive_text()) == {"type": "ready"}
        ws.close(1000)
    assert refused(ticket=ticket) == 4403  # spent
    assert client.get("/api/stepup").json()["registered"] == 1


def test_a_passkey_needs_the_pcs_code_and_a_known_origin(
    rig: Rig,
) -> None:
    daemon = rig.daemon()
    client = _client(daemon)
    head = {"origin": ORIGIN}
    assert client.post("/api/stepup/register-options", json={}, headers=head).status_code == 400
    wrong = client.post("/api/stepup/register-options", json={"code": "nope"}, headers=head)
    assert wrong.status_code == 400 and "code" in wrong.json()["detail"]
    code = daemon.stepup.enrolment_code()
    plain = client.post(
        "/api/stepup/register-options",
        json={"code": code},
        headers={"origin": "http://100.64.0.5:8420"},
    )
    assert plain.status_code == 403  # the daemon's own origin check refuses it first
    assert client.get("/api/stepup").json()["registered"] == 0


def test_a_second_passkey_needs_a_tap_of_the_first(rig: Rig) -> None:
    daemon = rig.daemon()
    client = _client(daemon)
    key = _enrol(client, daemon)
    head = {"origin": ORIGIN}
    assert client.post("/api/stepup/register-options", json={}, headers=head).status_code == 403
    ticket = _ticket(client, key)
    allowed = client.post("/api/stepup/register-options", json={"ticket": ticket}, headers=head)
    assert allowed.status_code == 200
