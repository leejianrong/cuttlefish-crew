"""Unit: the passkey step-up (CUT-318). A software authenticator stands in for the phone."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cuttlefish.fleet import stepup
from cuttlefish.fleet.stepup import StepUp, StepUpError
from soft_authenticator import SoftAuthenticator

ORIGIN = "https://pc.tailnet.ts.net"


def _enrol(su: StepUp, key: SoftAuthenticator, origin: str = ORIGIN) -> None:
    code = su.enrolment_code()
    options = json.loads(su.registration_options(origin, code=code))
    su.register(origin, key.create(options, origin), "phone")


def _ticket(su: StepUp, key: SoftAuthenticator, origin: str = ORIGIN) -> str:
    options = json.loads(su.authentication_options(origin))
    return su.authenticate(origin, key.get(options, origin))


def test_a_registered_passkey_earns_a_single_use_ticket(tmp_path: Path) -> None:
    su, key = StepUp(tmp_path / "p.db"), SoftAuthenticator()
    _enrol(su, key)
    ticket = _ticket(su, key)
    assert su.consume(ticket) is True
    assert su.consume(ticket) is False  # single use
    assert su.consume("made-up") is False and su.consume(None) is False


def test_the_first_passkey_needs_the_code_from_the_pcs_terminal(tmp_path: Path) -> None:
    su = StepUp(tmp_path / "p.db")
    assert su.enrolment_code()
    with pytest.raises(StepUpError, match="code"):
        su.registration_options(ORIGIN, code="not-it")
    with pytest.raises(StepUpError, match="code"):
        su.registration_options(ORIGIN, code=None)
    _enrol(su, SoftAuthenticator())
    assert su.enrolment_code() is None  # asked for once


def test_no_user_verification_is_refused(tmp_path: Path) -> None:
    su, key = StepUp(tmp_path / "p.db"), SoftAuthenticator()
    _enrol(su, key)
    key.flags = 0x01  # touched, but not verified by PIN or biometric
    with pytest.raises(StepUpError):
        _ticket(su, key)


def test_a_passkey_that_is_not_registered_gets_nothing(tmp_path: Path) -> None:
    su = StepUp(tmp_path / "p.db")
    _enrol(su, SoftAuthenticator())
    with pytest.raises(StepUpError, match="not registered"):
        _ticket(su, SoftAuthenticator())


def test_an_assertion_for_another_origin_is_refused(tmp_path: Path) -> None:
    su, key = StepUp(tmp_path / "p.db"), SoftAuthenticator()
    _enrol(su, key)
    options = json.loads(su.authentication_options(ORIGIN))
    with pytest.raises(StepUpError):
        su.authenticate(ORIGIN, key.get(options, "https://evil.example"))


def test_a_challenge_cannot_be_replayed(tmp_path: Path) -> None:
    su, key = StepUp(tmp_path / "p.db"), SoftAuthenticator()
    _enrol(su, key)
    options = json.loads(su.authentication_options(ORIGIN))
    answer = key.get(options, ORIGIN)
    su.authenticate(ORIGIN, answer)
    with pytest.raises(StepUpError, match="expired"):
        su.authenticate(ORIGIN, answer)


def test_a_ticket_and_a_challenge_expire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    su, key = StepUp(tmp_path / "p.db"), SoftAuthenticator()
    _enrol(su, key)
    ticket = _ticket(su, key)
    now = stepup.time.time()
    monkeypatch.setattr(stepup.time, "time", lambda: now + stepup.TICKET_TTL_S + 1)
    assert su.consume(ticket) is False
    su.authentication_options(ORIGIN)
    monkeypatch.setattr(
        stepup.time, "time", lambda: now + stepup.TICKET_TTL_S + stepup.CHALLENGE_TTL_S + 2
    )
    with pytest.raises(StepUpError, match="expired"):
        su.authenticate(ORIGIN, key.get({"challenge": "AAAA", "rpId": "pc.tailnet.ts.net"}, ORIGIN))


def test_plain_http_is_refused_but_localhost_is_a_secure_origin() -> None:
    with pytest.raises(StepUpError, match="https"):
        stepup.relying_party("http://100.64.0.5:8420")
    assert stepup.relying_party("http://localhost:8420") == ("localhost", "http://localhost:8420")
    assert stepup.relying_party(ORIGIN) == ("pc.tailnet.ts.net", ORIGIN)


def test_a_passkey_outlives_a_restart(tmp_path: Path) -> None:
    key = SoftAuthenticator()
    _enrol(StepUp(tmp_path / "p.db"), key)
    again = StepUp(tmp_path / "p.db")
    assert again.count() == 1 and again.enrolment_code() is None
    assert again.consume(_ticket(again, key))
