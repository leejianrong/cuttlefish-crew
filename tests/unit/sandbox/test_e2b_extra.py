"""CUT-400: e2b is an optional extra; asking for it without the package says how to get it."""

from __future__ import annotations

import sys

import pytest

from cuttlefish.config import ConfigError, resolve_sandbox_provider


def test_choosing_e2b_without_the_extra_says_how_to_install_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CUTTLEFISH_SANDBOX", "e2b")
    monkeypatch.setitem(sys.modules, "e2b", None)  # an import of it now raises ImportError
    monkeypatch.delitem(sys.modules, "cuttlefish.sandbox.e2b", raising=False)
    with pytest.raises(ConfigError, match=r"uv sync --extra e2b"):
        resolve_sandbox_provider()
