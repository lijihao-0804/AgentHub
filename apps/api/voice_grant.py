"""Detached site proof for a single numbered voice-project brief.

The existing five-field interview frame stays intact. A site signer signs
b"coach-voice-material-v1\\n" followed by UTF-8 canonical JSON of the fields
below, using the Coach transport secret. The proof contains issued_at,
expires_at, signature and optionally scope_digest, signed alongside frame.
Subject, conversation and request
come from the authenticated socket. No repository locator or text grant.

This check does not replace live voice authorization, dispatch checks or
ledger replay protection. Recheck on use, regardless of the panel lifetime.
"""

import hashlib
import hmac
import os
import re
import time
from typing import TYPE_CHECKING
from uuid import UUID

from apps.api.coach_privacy import check_private_input
from packages.core.canonical.json_hash import canonical_json
from packages.core.errors.exceptions import AgentHubError
from packages.voice.brief import validate_brief
from packages.voice.contracts import VoiceError
from packages.voice.practice import Brief

if TYPE_CHECKING:
    from apps.api.voice_access import VoiceGrant

_PROOF_FIELDS = {"issued_at", "expires_at", "signature"}


def accepted_brief(obj: dict, grant: "VoiceGrant", *, required: bool) -> Brief:
    """Admit an interview frame without passing proof metadata to practice."""
    if type(obj) is dict and "proof" in obj:
        frame = obj.copy()
        proof = frame.pop("proof")
        return verify_voice_grant(proof, grant=grant, frame=frame)
    brief = validate_brief(obj)
    if required and brief.sources:
        raise VoiceError("protocol")
    check_private_input(brief.role, {"material": brief.material})
    return brief


def verify_voice_grant(proof: object, *, grant: "VoiceGrant", frame: dict) -> Brief:
    """Verify against an admitted VoiceGrant. Return only the validated brief."""
    token = os.environ.get("AGENTHUB_COACH_TOKEN", "")
    if (
        type(proof) is not dict
        or proof.keys() not in (_PROOF_FIELDS, _PROOF_FIELDS | {"scope_digest"})
        or len(token) < 32
        or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token)
    ):
        raise VoiceError("protocol")
    issued, expires, signature = proof["issued_at"], proof["expires_at"], proof["signature"]
    now = int(time.time())
    if (
        type(issued) is not int
        or type(expires) is not int
        or not 0 < expires - issued <= 90
        or issued > now + 5
        or now >= expires
        or type(signature) is not str
        or not re.fullmatch("[a-f0-9]{64}", signature)
        or not all(
            isinstance(v, UUID) and v.int for v in (grant.access.subject_id, grant.conversation_id)
        )
        or type(grant.request_key) is not str
        or not re.fullmatch("[a-f0-9]{32}", grant.request_key)
    ):
        raise VoiceError("protocol")

    # Validate even short labels before any normalization. Ordinary unnumbered
    # practice has its own admission path and cannot represent signed sources.
    brief = validate_brief(frame)
    if not brief.sources:
        raise VoiceError("protocol")
    payload = {
        "subject_id": str(grant.access.subject_id),
        "conversation_id": str(grant.conversation_id),
        "request_key": grant.request_key,
        "issued_at": issued,
        "expires_at": expires,
        "frame": frame,
    }
    if "scope_digest" in proof:
        digest = proof["scope_digest"]
        if type(digest) is not str or not re.fullmatch("[a-f0-9]{64}", digest):
            raise VoiceError("protocol")
        payload["scope_digest"] = digest
    message = b"coach-voice-material-v1\n" + canonical_json(payload).encode("utf-8")
    expected = hmac.new(token.encode(), message, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise VoiceError("protocol")
    try:
        check_private_input(brief.role, {"material": brief.material})
    except AgentHubError:
        raise VoiceError("protocol") from None
    return brief
