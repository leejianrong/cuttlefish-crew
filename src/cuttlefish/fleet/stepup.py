"""A passkey step-up before a shell opens (CUT-318, ADR-0037, ADR-0039, ADR-0041).

A shell is typed access to the machine, so a stolen token alone must not open one. The shell's
websocket needs a **ticket**: single-use, valid for a minute, and issued only after a fresh WebAuthn
assertion (user verification required) from a passkey the owner registered. Nothing here sees a
command or any shell output.

Registering the *first* passkey needs a one-time **enrolment code** that ``cuttlefish serve`` prints
on the PC's own terminal, so a token reaching the daemon over the network cannot add its own key.
Every later passkey is added with a fresh assertion from an existing one. WebAuthn only runs on a
secure origin (https, or localhost): on plain http the page cannot call it, so the shell stays shut.
"""

from __future__ import annotations

import hmac
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes
from webauthn.helpers.exceptions import InvalidAuthenticationResponse, InvalidRegistrationResponse
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

CHALLENGE_TTL_S = 120.0
TICKET_TTL_S = 60.0
ENROLMENT_TTL_S = 15 * 60.0
RP_NAME = "cuttlefish-crew"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS passkeys (
    credential_id BLOB PRIMARY KEY, public_key BLOB NOT NULL, sign_count INTEGER NOT NULL,
    name TEXT NOT NULL, created_at REAL NOT NULL, last_used_at REAL
)"""


class StepUpError(RuntimeError):
    """A step-up request that is refused; the message is for the person."""


def relying_party(origin: str | None) -> tuple[str, str]:
    """``(rp_id, origin)`` for the page's own origin. WebAuthn works only on https or localhost."""
    parts = urlsplit(origin or "")
    host = parts.hostname or ""
    local = host in ("localhost", "127.0.0.1", "::1")
    if not host or (parts.scheme != "https" and not local):
        raise StepUpError(
            "A passkey needs an https page (for example Tailscale https) or localhost. "
            "This page is on plain http, so the shell stays closed."
        )
    return host, f"{parts.scheme}://{parts.netloc}"


class StepUp:
    def __init__(self, db: Path) -> None:
        self._db = db
        self._challenges: dict[str, tuple[bytes, float]] = {}
        self._tickets: dict[str, float] = {}
        self._enrolment: tuple[str, float] | None = None

    def _connect(self) -> sqlite3.Connection:
        self._db.parent.mkdir(parents=True, exist_ok=True)
        fresh = not self._db.exists()
        conn = sqlite3.connect(self._db)
        conn.execute(_SCHEMA)
        if fresh:
            self._db.chmod(0o600)
        return conn

    def count(self) -> int:
        if not self._db.exists():  # reading never creates the file
            return 0
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM passkeys").fetchone()[0])

    def names(self) -> list[dict[str, Any]]:
        if not self._db.exists():
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT name, created_at, last_used_at FROM passkeys ORDER BY created_at"
            ).fetchall()
        return [{"name": n, "created_at": c, "last_used_at": u} for n, c, u in rows]

    def enrolment_code(self) -> str | None:
        """The code printed on the PC's terminal while no passkey exists; ``None`` once one does."""
        if self.count():
            return None
        if self._enrolment is None or self._enrolment[1] < time.time():
            self._enrolment = (secrets.token_hex(4), time.time() + ENROLMENT_TTL_S)
        return self._enrolment[0]

    def _take_challenge(self, kind: str) -> bytes:
        challenge, expires = self._challenges.pop(kind, (b"", 0.0))
        if not challenge or expires < time.time():
            raise StepUpError("That request expired. Start again.")
        return challenge

    def registration_options(self, origin: str | None, *, code: str | None) -> str:
        rp_id, _ = relying_party(origin)
        expected = self.enrolment_code()
        if expected is not None and not (code and hmac.compare_digest(code.strip(), expected)):
            raise StepUpError("Enter the code printed in the terminal where cuttlefish serve runs.")
        options = generate_registration_options(
            rp_id=rp_id,
            rp_name=RP_NAME,
            user_name="owner",
            user_id=b"cuttlefish-owner",
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.PREFERRED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
            exclude_credentials=[PublicKeyCredentialDescriptor(id=i) for i in self._ids()],
        )
        self._challenges["register"] = (options.challenge, time.time() + CHALLENGE_TTL_S)
        return options_to_json(options)

    def register(self, origin: str | None, credential: dict[str, Any], name: str) -> None:
        rp_id, page = relying_party(origin)
        try:
            verified = verify_registration_response(
                credential=credential,
                expected_challenge=self._take_challenge("register"),
                expected_rp_id=rp_id,
                expected_origin=page,
                require_user_verification=True,
            )
        except InvalidRegistrationResponse as exc:
            raise StepUpError(f"The passkey was not accepted: {exc}") from exc
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO passkeys VALUES (?, ?, ?, ?, ?, NULL)",
                (verified.credential_id, verified.credential_public_key, verified.sign_count,
                 name.strip()[:40] or "passkey", time.time()),
            )  # fmt: skip
        self._enrolment = None

    def _ids(self) -> list[bytes]:
        if not self._db.exists():
            return []
        with self._connect() as conn:
            return [bytes(r[0]) for r in conn.execute("SELECT credential_id FROM passkeys")]

    def authentication_options(self, origin: str | None) -> str:
        rp_id, _ = relying_party(origin)
        ids = self._ids()
        if not ids:
            raise StepUpError("No passkey is registered yet.")
        options = generate_authentication_options(
            rp_id=rp_id,
            allow_credentials=[PublicKeyCredentialDescriptor(id=i) for i in ids],
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        self._challenges["assert"] = (options.challenge, time.time() + CHALLENGE_TTL_S)
        return options_to_json(options)

    def authenticate(self, origin: str | None, credential: dict[str, Any]) -> str:
        """Verify a fresh assertion and return a one-minute, single-use ticket."""
        rp_id, page = relying_party(origin)
        challenge = self._take_challenge("assert")
        try:
            raw_id = base64url_to_bytes(str(credential.get("rawId") or credential.get("id")))
        except (ValueError, TypeError) as exc:
            raise StepUpError("That assertion is malformed.") from exc
        with self._connect() as conn:
            row = conn.execute(
                "SELECT public_key, sign_count FROM passkeys WHERE credential_id = ?", (raw_id,)
            ).fetchone()
            if row is None:
                raise StepUpError("That passkey is not registered here.")
            try:
                verified = verify_authentication_response(
                    credential=credential,
                    expected_challenge=challenge,
                    expected_rp_id=rp_id,
                    expected_origin=page,
                    credential_public_key=bytes(row[0]),
                    credential_current_sign_count=int(row[1]),
                    require_user_verification=True,
                )
            except InvalidAuthenticationResponse as exc:
                raise StepUpError(f"The passkey was not accepted: {exc}") from exc
            conn.execute(
                "UPDATE passkeys SET sign_count = ?, last_used_at = ? WHERE credential_id = ?",
                (verified.new_sign_count, time.time(), raw_id),
            )
        return self._issue()

    def _issue(self) -> str:
        now = time.time()
        self._tickets = {t: e for t, e in self._tickets.items() if e > now}
        ticket = secrets.token_urlsafe(24)
        self._tickets[ticket] = now + TICKET_TTL_S
        return ticket

    def consume(self, ticket: object) -> bool:
        """True once for a ticket this daemon issued and that has not expired."""
        expires = self._tickets.pop(ticket, 0.0) if isinstance(ticket, str) else 0.0
        return expires > time.time()
