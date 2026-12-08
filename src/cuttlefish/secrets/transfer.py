"""Bulk secrets in and out as dotenv, JSON or TOML (CUT-323); YAML is not read (no dependency)."""

from __future__ import annotations

import io
import json
import tomllib
from collections.abc import Mapping

from dotenv import dotenv_values

from cuttlefish.secrets.store import check_name, check_value

FORMATS = ("dotenv", "json", "toml")


def parse(text: str, fmt: str) -> dict[str, str]:
    """``name -> value`` from a file's text. Raises ``ValueError`` naming the first bad entry, so an
    import is all-or-nothing."""
    raw: Mapping[str, object]
    if fmt == "dotenv":
        raw = {k: v for k, v in dotenv_values(stream=io.StringIO(text)).items() if v is not None}
    elif fmt == "json":
        raw = json.loads(text)
    elif fmt == "toml":
        raw = tomllib.loads(text)
    else:
        raise ValueError(f"unknown format {fmt!r}; one of {', '.join(FORMATS)}")
    if not isinstance(raw, dict):
        raise ValueError("expected a flat table of NAME = value")
    found: dict[str, str] = {}
    for name, value in raw.items():
        if not isinstance(value, str):
            raise ValueError(f"{name}: a secret's value must be a string")
        check_name(name)
        check_value(value)
        found[name] = value
    return found


def dump(values: Mapping[str, str], fmt: str) -> str:
    """The text of `values` in `fmt`, one name per line, sorted."""
    items = sorted(values.items())
    if fmt == "json":
        return json.dumps(dict(items), indent=2) + "\n"
    if fmt == "toml":
        return "".join(f"{k} = {json.dumps(v)}\n" for k, v in items)
    if fmt == "dotenv":
        return "".join(f'{k}="{_escape(v)}"\n' for k, v in items)
    raise ValueError(f"unknown format {fmt!r}; one of {', '.join(FORMATS)}")


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
