from __future__ import annotations

from cuttlefish.fleet.shells import ShellRegistry


def test_a_listed_shell_can_be_killed_by_id_and_a_device_revoke_ends_all_its_shells() -> None:
    reg = ShellRegistry()
    mine = reg.add("p1", "phone")
    also_mine = reg.add("p2", "phone")
    other = reg.add("p1", "local")
    assert [(s["project_id"], s["device"]) for s in reg.list()] == [
        ("p1", "phone"),
        ("p2", "phone"),
        ("p1", "local"),
    ]
    assert reg.kill("nope") is False and reg.kill(other.id) is True
    assert other.ended.is_set() and not mine.ended.is_set()
    assert reg.kill_device("phone") == 2
    assert mine.ended.is_set() and also_mine.ended.is_set()
    reg.remove(mine)
    assert [s["id"] for s in reg.list()] == [also_mine.id, other.id]
