"""Unit: secrets import and export formats (CUT-323)."""

from __future__ import annotations

import pytest

from cuttlefish.secrets.transfer import FORMATS, dump, parse

TRICKY = {"A_KEY": 'with "quotes" and \\ slash', "B_KEY": "line1\nline2", "C_KEY": "plain"}


@pytest.mark.parametrize("fmt", FORMATS)
def test_a_round_trip_keeps_every_name_and_value(fmt: str) -> None:
    assert parse(dump(TRICKY, fmt), fmt) == TRICKY


def test_dotenv_comments_and_export_lines_are_read() -> None:
    assert parse("# c\nA_KEY=1\nB_KEY='two'\n", "dotenv") == {"A_KEY": "1", "B_KEY": "two"}


@pytest.mark.parametrize(
    ("text", "fmt"),
    [('{"bad name": "x"}', "json"), ('{"A": 1}', "json"), ("[1]", "json"), ('{"A": ""}', "json")],
)
def test_a_bad_entry_refuses_the_whole_file(text: str, fmt: str) -> None:
    with pytest.raises(ValueError):
        parse(text, fmt)


def test_an_unknown_format_is_refused() -> None:
    with pytest.raises(ValueError):
        parse("", "yaml")
