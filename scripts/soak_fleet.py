"""Soak a fleet of fake-agent projects and check nothing leaks between them (CUT-331).

    uv run python scripts/soak_fleet.py --hours 3 [--projects 15] [--out /tmp/soak]

Starts its own ``cuttlefish serve`` in a scratch HOME (never yours), with a fake ``claude`` that
calls no model. Registers N projects, each with its own canary secret, starts each one's agent
session in tmux, then loops for the given time: rotate a random project's secret, raise a
decision card with a unique question, answer older ones. Every cycle it checks that

* the pending cards are exactly the ones raised and not yet answered (none lost, none duplicated),
* a project's secrets list names only its own secret, and no canary value appears in any API answer,
* at the end, no canary value sits in any journal or log on disk, each fake agent ran in its own
  project folder, and no project's agent-session record names another project's folder. (An agent
  session in tmux is not handed project secrets, so the secrets check is on the API and the disk.)

It samples the daemon's memory and CPU every minute and prints a summary. Exit 1 on a violation.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib import error, request

FAKE_CLAUDE = """#!/bin/sh
pwd -P > "$PWD/agent-cwd.txt"
exec sleep 100000
"""


def call(base: str, token: str, method: str, path: str, body: Any = None) -> Any:
    data = None if body is None else json.dumps(body).encode()
    req = request.Request(base + path, data=data, method=method)
    req.add_header("x-cuttlefish-token", token)
    req.add_header("content-type", "application/json")
    try:
        with request.urlopen(req, timeout=30) as response:
            raw = response.read()
    except error.HTTPError as exc:
        raise SystemExit(f"{method} {path} -> {exc.code} {exc.read()[:200]!r}") from exc
    return json.loads(raw) if raw else None


def rss_and_ticks(pid: int) -> tuple[int, int]:
    status = Path(f"/proc/{pid}/status").read_text()
    rss_kb = next(int(line.split()[1]) for line in status.splitlines() if line.startswith("VmRSS"))
    stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return rss_kb, int(stat[11]) + int(stat[12])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=3.0)
    ap.add_argument("--projects", type=int, default=15)
    ap.add_argument("--out", default=None, help="scratch dir (default: a new temp dir)")
    ap.add_argument("--port", type=int, default=8461)
    args = ap.parse_args()

    out = Path(args.out or tempfile.mkdtemp(prefix="soak-"))
    out.mkdir(parents=True, exist_ok=True)
    home = out / "home"
    if home.exists():
        raise SystemExit(f"{home} exists; use a fresh --out")
    (home / "bin").mkdir(parents=True)
    claude = home / "bin" / "claude"
    claude.write_text(FAKE_CLAUDE)
    claude.chmod(0o755)
    from cryptography.fernet import Fernet

    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{home / 'bin'}:{os.environ['PATH']}",
        "CUTTLEFISH_SECRETS_KEY": Fernet.generate_key().decode(),
        "CUTTLEFISH_AGENT_BACKEND": "claude-code",
    }
    log = (out / "serve.log").open("w")
    daemon = subprocess.Popen(
        ["uv", "run", "cuttlefish", "serve", "--port", str(args.port)],
        env=env, stdout=log, stderr=subprocess.STDOUT,
    )  # fmt: skip
    violations: list[str] = []
    try:
        base, token = wait_for_daemon(out / "serve.log")
        # `uv run` is the parent; the daemon is its child.
        pid = int(subprocess.check_output(["pgrep", "-P", str(daemon.pid)]).split()[0])
        run(base, token, pid, home, out, args, violations)
    finally:
        daemon.terminate()
        try:
            daemon.wait(20)
        except subprocess.TimeoutExpired:
            daemon.kill()
        subprocess.run(
            ["tmux", "-S", str(home / ".cuttlefish" / "tmux.sock"), "kill-server"],
            capture_output=True,
        )
    scan_disk(home, violations)
    print(f"\nviolations: {len(violations)}")
    for line in violations[:20]:
        print("  ", line)
    print(f"output kept in {out}")
    return 1 if violations else 0


def wait_for_daemon(log: Path) -> tuple[str, str]:
    for _ in range(120):
        text = log.read_text()
        if "x-cuttlefish-token:" in text:
            line = next(x for x in text.splitlines() if "x-cuttlefish-token:" in x)
            base = line.split("http://", 1)[1].split()[0]
            return "http://" + base, line.split("x-cuttlefish-token:")[1].split()[0]
        time.sleep(1)
    raise SystemExit("the daemon never printed its address")


def run(base: str, token: str, pid: int, home: Path, out: Path, args: Any, bad: list[str]) -> None:
    n = args.projects
    canary: dict[str, str] = {}
    ids: list[str] = []
    roots: list[Path] = []
    call(
        base,
        token,
        "PUT",
        "/api/secrets/SHARED_TOKEN",
        {"value": "canary-shared-" + secrets.token_hex(8)},
    )
    for i in range(n):
        root = home / "projects" / f"p{i}"
        root.mkdir(parents=True)
        roots.append(root)
        project = call(
            base, token, "POST", "/api/projects",
            {"name": f"soak-{i:02d}", "root": str(root), "backend": "claude-code"},
        )  # fmt: skip
        ids.append(project["id"])
        canary[ids[i]] = f"canary-{i:02d}-{secrets.token_hex(8)}"
        call(
            base,
            token,
            "PUT",
            f"/api/projects/{ids[i]}/secrets/P{i}_TOKEN",
            {"value": canary[ids[i]]},
        )
    for pid_ in ids:
        call(base, token, "POST", f"/api/projects/{pid_}/agent-session/start", {})

    samples = (out / "samples.csv").open("w")
    samples.write("minute,rss_mb,cpu_s\n")
    pending: dict[str, str] = {}  # request id -> question
    raised = answered = rotations = 0
    start = time.monotonic()
    end = start + args.hours * 3600
    next_sample = start
    clk = os.sysconf("SC_CLK_TCK")
    first_rss = 0
    peak_rss = 0
    while time.monotonic() < end:
        i = random.randrange(n)
        action = random.random()
        if action < 0.4:
            canary[ids[i]] = f"canary-{i:02d}-{secrets.token_hex(8)}"
            call(
                base,
                token,
                "PUT",
                f"/api/projects/{ids[i]}/secrets/P{i}_TOKEN",
                {"value": canary[ids[i]]},
            )
            rotations += 1
        elif action < 0.8 or not pending:
            question = f"soak-q-{raised}-project-{i}"
            reply = call(
                base, token, "POST", f"/api/projects/{ids[i]}/decisions",
                {"question": question, "options": ["A", "B"], "recommended": "A"},
            )  # fmt: skip
            pending[reply["request_id"]] = question
            raised += 1
        else:
            rid = random.choice(list(pending))
            owner = next(c["project_id"] for c in listing(base, token) if c["id"] == rid)
            call(
                base,
                token,
                "POST",
                f"/api/projects/{owner}/requests/{rid}/answer",
                {"answer": "answer", "text": "A"},
            )
            del pending[rid]
            answered += 1
        check_cards(base, token, pending, bad)
        check_secrets(base, token, ids, bad, [*canary.values()], canary)
        now = time.monotonic()
        if now >= next_sample:
            rss_kb, ticks = rss_and_ticks(pid)
            first_rss = first_rss or rss_kb
            peak_rss = max(peak_rss, rss_kb)
            samples.write(f"{(now - start) / 60:.0f},{rss_kb / 1024:.0f},{ticks / clk:.0f}\n")
            samples.flush()
            next_sample = now + 60
        if len(bad) > 50:
            break
        time.sleep(random.uniform(2, 8))
    rss_kb, ticks = rss_and_ticks(pid)
    for k, (root, project_id) in enumerate(zip(roots, ids, strict=True)):
        seen = root / "agent-cwd.txt"
        if not seen.exists():
            bad.append(f"project {k}: the fake agent never started")
        elif seen.read_text().strip() != str(root.resolve()):
            bad.append(f"project {k}: the agent ran in {seen.read_text().strip()}")
        record = json.dumps(call(base, token, "GET", f"/api/projects/{project_id}/agent-session"))
        other = [str(r) for r in roots if r != root and str(r) in record]
        if other:
            bad.append(f"project {k}: its session record names {other}")
    minutes = (time.monotonic() - start) / 60
    print(
        f"ran {minutes:.0f} min: {raised} cards raised, {answered} answered, {len(pending)} left"
        f" pending, {rotations} rotations; daemon RSS {first_rss / 1024:.0f} -> "
        f"{rss_kb / 1024:.0f} MB (peak {peak_rss / 1024:.0f}), CPU {ticks / clk:.0f} s total "
        f"({ticks / clk / (minutes * 60) * 100:.1f}% of one core)"
    )


def listing(base: str, token: str) -> list[dict[str, Any]]:
    return call(base, token, "GET", "/api/requests")["requests"]  # type: ignore[no-any-return]


def check_cards(base: str, token: str, pending: dict[str, str], bad: list[str]) -> None:
    cards = [c for c in listing(base, token) if str(c.get("detail", "")).startswith("soak-q-")]
    ids = [c["id"] for c in cards]
    if len(ids) != len(set(ids)):
        bad.append("a decision card is listed twice")
    if set(ids) != set(pending):
        bad.append(f"cards differ: lost {set(pending) - set(ids)}, extra {set(ids) - set(pending)}")
    for card in cards:
        want = pending.get(card["id"])
        if want and card["detail"] != want:
            bad.append(f"card {card['id']} changed its question")
        if want and not card["project_name"].endswith(want.rsplit("-", 1)[1].zfill(2)):
            bad.append(f"card {card['id']} is filed under {card['project_name']}")


def check_secrets(
    base: str,
    token: str,
    ids: list[str],
    bad: list[str],
    canaries: list[str],
    canary: dict[str, str],
) -> None:
    k = random.randrange(len(ids))
    body = json.dumps(call(base, token, "GET", f"/api/projects/{ids[k]}/secrets"))
    for value in canaries:
        if value in body:
            bad.append("a canary value came back from the secrets list")
    foreign = [f"P{j}_TOKEN" for j in range(len(ids)) if j != k and f"P{j}_TOKEN" in body]
    if foreign:
        bad.append(f"project {k} lists {foreign}")
    audit = json.dumps(call(base, token, "GET", "/api/secrets/audit"))
    if any(value in audit for value in canaries):
        bad.append("a canary value is in the audit log")


def scan_disk(home: Path, bad: list[str]) -> None:
    hits = subprocess.run(
        ["grep", "-rIl", "-E", "canary-[0-9]{2}-[0-9a-f]{16}", str(home)],
        capture_output=True, text=True,
    ).stdout.split()  # fmt: skip
    for path in hits:
        bad.append(f"a canary value is in plain text in {path}")


if __name__ == "__main__":
    sys.exit(main())
