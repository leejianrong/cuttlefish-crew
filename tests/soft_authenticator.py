"""A software WebAuthn authenticator for tests (CUT-318): an ES256 key that answers the way a
platform authenticator does, with user verification on and a counter that goes up."""

from __future__ import annotations

import hashlib
import json
import os
import struct
from typing import Any

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url

UP, UV, AT = 0x01, 0x04, 0x40


class SoftAuthenticator:
    def __init__(self, uv: bool = True) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(16)
        self.count = 0
        self.flags = UP | (UV if uv else 0)

    def _client(self, kind: str, challenge: str, origin: str) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin}).encode()

    def create(self, options: dict[str, Any], origin: str) -> dict[str, Any]:
        rp = hashlib.sha256(options["rp"]["id"].encode()).digest()
        nums = self.key.public_key().public_numbers()
        cose = cbor2.dumps(
            {1: 2, 3: -7, -1: 1, -2: nums.x.to_bytes(32, "big"), -3: nums.y.to_bytes(32, "big")}
        )
        data = rp + bytes([self.flags | AT]) + struct.pack(">I", 0)
        data += bytes(16) + struct.pack(">H", len(self.cred_id)) + self.cred_id + cose
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": data})
        client = self._client("webauthn.create", options["challenge"], origin)
        return {
            "id": bytes_to_base64url(self.cred_id),
            "rawId": bytes_to_base64url(self.cred_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": bytes_to_base64url(client),
                "attestationObject": bytes_to_base64url(attestation),
            },
            "clientExtensionResults": {},
        }

    def get(self, options: dict[str, Any], origin: str) -> dict[str, Any]:
        self.count += 1
        rp = hashlib.sha256(options["rpId"].encode()).digest()
        data = rp + bytes([self.flags]) + struct.pack(">I", self.count)
        client = self._client("webauthn.get", options["challenge"], origin)
        signature = self.key.sign(data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {
            "id": bytes_to_base64url(self.cred_id),
            "rawId": bytes_to_base64url(self.cred_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": bytes_to_base64url(client),
                "authenticatorData": bytes_to_base64url(data),
                "signature": bytes_to_base64url(signature),
            },
            "clientExtensionResults": {},
        }


def challenge_of(options: dict[str, Any]) -> bytes:
    return base64url_to_bytes(options["challenge"])


ORIGIN = "http://localhost:8420"  # localhost is a secure origin, so WebAuthn runs on it


def enrol(client: Any, daemon: Any) -> SoftAuthenticator:
    """Register a software passkey the way the page does, with the code the PC's terminal shows."""
    key, head = SoftAuthenticator(), {"origin": ORIGIN}
    code = daemon.stepup.enrolment_code()
    options = client.post("/api/stepup/register-options", json={"code": code}, headers=head)
    assert options.status_code == 200, options.text
    done = client.post(
        "/api/stepup/register",
        json={"credential": key.create(options.json(), ORIGIN)},
        headers=head,
    )
    assert done.json() == {"registered": 1}
    return key


def ticket(client: Any, key: SoftAuthenticator) -> str:
    head = {"origin": ORIGIN}
    options = client.post("/api/stepup/options", headers=head).json()
    answer = client.post(
        "/api/stepup/assert", json={"credential": key.get(options, ORIGIN)}, headers=head
    )
    return str(answer.json()["ticket"])
