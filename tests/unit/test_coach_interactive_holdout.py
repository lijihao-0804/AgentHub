"""Only synthetic fixtures. Never open the operator's sealed packet in CI."""

import hashlib
import json
from uuid import uuid4

import pytest

from packages.evaluation.blind_review import packet
from scripts import coach_holdout
from scripts import coach_interactive_holdout as gate
from tests.unit.test_coach_holdout import candidate


def row():
    return {
        "family": "private-family",
        "id": "opaque-id",
        "body": {"input_text": "question", "presentation": "interactive-v1"},
        "rubric": {"truth": "criterion"},
    }


def allow(*args, **kwargs):
    return {"presentation": "interactive-v1"}


def deny(*args, **kwargs):
    return None


def _collect(events):
    return gate.collect([row()], events, offer=allow, project=lambda *_: {})


def test_ledger_binds_candidate_and_refuses_cross_schema_reuse(tmp_path):
    raw = json.dumps([row()]).encode()
    path = tmp_path / "sealed" / "trial.json"
    path.parent.mkdir()
    path.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    build = candidate()
    rows = gate.expose(tmp_path, {"trial": sha}, build)
    record = json.loads((tmp_path / "exposures" / f"{sha}.json").read_bytes())
    assert record["candidate"] == build and record["schema"] == gate.VERSION
    with pytest.raises(FileExistsError):
        coach_holdout.expose(tmp_path, {"trial": sha}, candidate())
    assert gate.groups(rows, allow) == [[row()["body"]]]
    assert gate.groups(rows, deny) == [[{"input_text": "question"}]]


@pytest.mark.parametrize(
    "field",
    [
        "client_token",
        "learning_context",
        "rubric",
        "page_context",
        "view_event",
        "answer",
        "session",
    ],
)
def test_no_metadata_or_identity_in_requests(field):
    data = row()
    data["body"][field] = "must not leak"
    with pytest.raises(ValueError):
        gate.groups([data], allow)


@pytest.mark.parametrize(
    "events",
    [
        [],
        [{"attempt": False}, {"failed": 0}, {"revoked": 0}],
        [{"attempt": 0}, {"attempt": 0}, {"revoked": 0}],
        [{"attempt": 0}, {"failed": 0}],
        [{"attempt": 0}, {"failed": 0}, {"revoked": 0}, False],
    ],
)
def test_unreconciled_evidence_cannot_score(events):
    with pytest.raises(ValueError):
        _collect(events)


def test_failure_and_projection_loss_are_not_silent_passes():
    result = _collect([{"attempt": 0}, {"failed": 0}, {"revoked": 0}])
    assert result[0]["errors"] == ["generation"]
    event = {"index": 0, "answer": "[[ui:none]]", "interactive_view": {"irrelevant": 0}}
    result = _collect([{"attempt": 0}, event, {"revoked": 0}])
    assert result[0]["errors"] == ["body", "projection"]
    assert not coach_holdout.projection_matches({}, event)


def test_blind_packet_hides_origin_and_automatic_outcome():
    reviewers = (uuid4(), uuid4())
    result = _collect([{"attempt": 0}, {"index": 0, "answer": "reply", "line": 1}, {"revoked": 0}])
    plan = gate.blind_plan(
        [row()], result, submitter=uuid4(), reviewers=reviewers, adjudicator=uuid4()
    )
    encoded = packet(plan, reviewers[0]).model_dump_json()
    assert "criterion" in encoded and "reply" in encoded
    assert not any(x in encoded for x in ["opaque-id", "private-family", "unexpected_decoration"])
    assert packet(plan, reviewers[0]).digest != packet(plan, reviewers[1]).digest
