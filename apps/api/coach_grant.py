"""Verify a short-lived site grant before exposing its facts to a Coach turn."""

import hashlib
import hmac
import os
import time
from uuid import UUID

from apps.api.coach_learning import LearningGrant
from packages.core.canonical.json_hash import canonical_json
from packages.core.errors.exceptions import AgentHubError


def _denied() -> AgentHubError:
    return AgentHubError("FORBIDDEN", "Coach access denied.", 403)


def verify_learning(
    grant: LearningGrant,
    *,
    subject_id: UUID,
    conversation_id: UUID,
    client_token: str,
    problem_id: int | None,
) -> dict:
    """Return only signed facts so a renewal leaves the semantic request unchanged."""
    try:
        token = os.environ["AGENTHUB_COACH_TOKEN"]
    except KeyError:
        raise _denied() from None
    if not token:
        raise _denied()

    payload = grant.model_dump(mode="json", exclude={"signature"}, exclude_none=True)
    message = b"coach-learning-v1\n" + canonical_json(payload).encode()
    expected = hmac.new(token.encode(), message, hashlib.sha256).hexdigest()
    now = int(time.time())
    facts = payload["facts"]
    if not (
        grant.signature.isascii()
        and hmac.compare_digest(expected, grant.signature)
        and 0 < grant.expires_at - grant.issued_at <= 90
        and grant.issued_at <= now + 5
        and now < grant.expires_at
        and grant.subject_id == str(subject_id)
        and grant.conversation_id == str(conversation_id)
        and grant.client_token == client_token
        and (problem_id is None or not {"profile", "project"}.intersection(facts))
        and (
            problem_id is None
            or "progress" not in facts
            or facts["progress"]["problem_id"] == problem_id
        )
    ):
        raise _denied()
    return facts
