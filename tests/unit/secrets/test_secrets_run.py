"""Unit: `cuttlefish secrets run` passes a project's secrets to a command (CUT-325)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from cuttlefish.secrets.store import SecretsStore, generate_key


def _run(tmp_path: Path, key: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from cuttlefish.cli import main; raise SystemExit(main(sys.argv[1:]))",
            "secrets",
            "run",
            "--project",
            "p",
            *args,
        ],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "CUTTLEFISH_SECRETS_KEY": key, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_command_sees_the_secrets_and_only_limits_them(tmp_path: Path) -> None:
    key = generate_key()
    store = SecretsStore.open(tmp_path / ".cuttlefish" / "secrets.db", key=key)
    store.set("p", "ONE", "first")
    store.set("p", "TWO", "second")
    store.close()
    show = "echo one=${ONE-absent} two=${TWO-absent} key=${CUTTLEFISH_SECRETS_KEY+leaked}"
    everything = _run(tmp_path, key, "--", "sh", "-c", show)
    assert "one=first two=second" in everything.stdout
    only_one = _run(tmp_path, key, "--only", "ONE", "--", "sh", "-c", show)
    assert "one=first two=absent" in only_one.stdout


def test_an_unknown_only_name_runs_nothing(tmp_path: Path) -> None:
    key = generate_key()
    SecretsStore.open(tmp_path / ".cuttlefish" / "secrets.db", key=key).close()
    result = _run(tmp_path, key, "--only", "NOPE", "--", "sh", "-c", "echo ran")
    assert result.returncode != 0 and "ran" not in result.stdout


def test_a_piped_multi_line_value_keeps_every_line(tmp_path: Path) -> None:
    key = generate_key()
    pem = "-----BEGIN KEY-----\nAAAABBBB\n-----END KEY-----"
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from cuttlefish.cli import main; raise SystemExit(main(sys.argv[1:]))",
            "secrets",
            "set",
            "--project",
            "p",
            "DEPLOY_KEY_FILE",
        ],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "CUTTLEFISH_SECRETS_KEY": key, "HOME": str(tmp_path)},
        input=pem + "\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    store = SecretsStore.open(tmp_path / ".cuttlefish" / "secrets.db", key=key)
    assert store.get("p", "DEPLOY_KEY_FILE") == pem
    store.close()
