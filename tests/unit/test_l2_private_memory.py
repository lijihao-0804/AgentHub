import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from apps.api.routes.agents import _memory_response
from apps.worker.tasks.memories import (
    _deserialize_private_candidates,
    _serialize_private_candidates,
)
from packages.memory.contracts import MemoryCandidate
from packages.memory.extraction import parse_candidates
from packages.memory.models import WorkspaceMemory
from packages.memory.store import normalize_candidate, safe_memory_view
from tests.unit.test_b2_long_term_memory import _response

SECRET = "sk-L2SyntheticMarker123456789"
GOOD = "Release day is Friday"
SOURCE = f"Use UTC for reports {SECRET}. {GOOD}"


def test_mixed_candidates_are_filtered_at_each_private_boundary():
    good = MemoryCandidate(GOOD, "FACT", evidence=GOOD)
    raw = (
        MemoryCandidate("Use UTC for reports", "FACT", evidence=SOURCE),
        MemoryCandidate(SECRET, "FACT", evidence=GOOD),
        good,
    )
    payload = [vars_for_json(c) for c in raw]
    response = _response(json.dumps({"memories": payload}))
    assert parse_candidates(response, user_input=SOURCE) == (good,)
    assert _serialize_private_candidates(raw) == [payload[-1]]
    assert [normalize_candidate(c) for c in raw] == [None, None, good]
    restored = _deserialize_private_candidates(
        [None, *payload, dict(payload[-1], evidence="absent")], user_input=SOURCE
    )
    assert restored == (good,)
    assert SECRET not in json.dumps(_serialize_private_candidates(restored))


def vars_for_json(candidate):
    return {"content": candidate.content, "kind": candidate.kind, "evidence": candidate.evidence}


@pytest.mark.parametrize("content,evidence", [(GOOD, SOURCE), (SECRET, GOOD)])
def test_legacy_private_response_redacts_without_mutating_row(content, evidence):
    row = WorkspaceMemory(
        id=uuid4(),
        workspace_id=uuid4(),
        agent_id=uuid4(),
        owner_user_id=uuid4(),
        content=content,
        kind="FACT",
        status="ACTIVE",
        salience=1,
        provenance={"evidence": evidence, "source": "extraction"},
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    result = _memory_response(safe_memory_view(row))
    assert SECRET not in result.model_dump_json()
    assert result.provenance["source"] == "extraction"
    assert row.content == content and row.provenance["evidence"] == evidence
