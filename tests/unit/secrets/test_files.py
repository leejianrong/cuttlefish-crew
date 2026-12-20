from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from cuttlefish.secrets.files import materialized, sweep

PEM = "-----BEGIN KEY-----\nAAAABBBBCCCCDDDD\n-----END KEY-----\n"


def test_a_file_secret_becomes_a_private_file_and_vanishes_after_the_block(tmp_path: Path) -> None:
    with materialized({"DEPLOY_KEY_FILE": PEM, "TOKEN": "t"}, base=tmp_path) as out:
        path = Path(out["DEPLOY_KEY_FILE"])
        assert path.read_text() == PEM
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert out["TOKEN"] == "t"
    assert not path.exists()
    assert list(tmp_path.iterdir()) == []


def test_a_value_without_a_final_newline_gets_one(tmp_path: Path) -> None:
    with materialized({"K_FILE": PEM.rstrip("\n")}, base=tmp_path) as out:
        assert Path(out["K_FILE"]).read_text() == PEM


def test_the_file_is_removed_when_the_round_raises(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError), materialized({"K_FILE": PEM}, base=tmp_path):
        raise RuntimeError("agent crashed")
    assert list(tmp_path.iterdir()) == []


def test_no_file_secret_touches_the_disk(tmp_path: Path) -> None:
    with materialized({"TOKEN": "t"}, base=tmp_path) as out:
        assert out == {"TOKEN": "t"}
        assert list(tmp_path.iterdir()) == []


def test_a_killed_process_leaves_a_directory_the_next_round_sweeps(tmp_path: Path) -> None:
    dead = tmp_path / "cuttlefish-secrets-999999999-abc"
    dead.mkdir()
    (dead / "K_FILE").write_text(PEM)
    mine = tmp_path / f"cuttlefish-secrets-{os.getpid()}-abc"
    mine.mkdir()
    sweep(tmp_path)
    assert not dead.exists()
    assert mine.exists()
