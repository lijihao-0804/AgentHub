"""The grading queue is paired by frozen request, never by file enumeration order."""

import json
from hashlib import sha256
from uuid import uuid4

import pytest

from packages.evaluation.external import summarize
from scripts.external_evaluation import report_summary
from scripts.interviewforge_v3 import (
    Observation,
    Schedule,
    Slot,
    independent_reviews,
    join,
)
from tests.unit.test_ifv3_receipts import _sample


def test_report_includes_only_channel_bound_measurements():
    rows = [
        dict(
            status="FINAL",
            verdict="PASS",
            cost_cny="0",
            latency_ms=90,
            milestones={"first_text_ms": 0},
        )
    ]
    summary = summarize(rows, milestones=["first_text_ms"])
    summary["milestones"]["first_text_ms"]["secret"] = "excluded"
    data = {"channel": "COACH", "summary": summary}
    assert report_summary(data)["milestones"]["first_text_ms"] == {
        "count": 1,
        "p50_ms": 0,
        "p95_ms": 0,
    }
    with pytest.raises(ValueError):
        report_summary({**data, "channel": "VOICE"})
    summary["milestones"]["first_text_ms"]["count"] = True
    with pytest.raises(ValueError):
        report_summary(data)


def _pair(root, channel):
    m = _sample(root, channel)["manifest"]
    q = uuid4()
    slot = Slot(request_id=q, width=390, input_hash="1" * 64)
    schedule = Schedule(
        paper_hash=m["paper_hash"],
        rubric_hash=m["rubric_hash"],
        protocol_hash="b" * 64,
        channel=channel,
        slots=[slot],
    )
    m["method_hash"] = schedule.method_hash()
    proof = {
        "passed": True,
        "identity_match": True,
        "terminal": True,
        "other_subject_denied": True,
        "other_conversation_denied": True,
        "input_sha256": slot.input_hash,
        "final_output_sha256": "2" * 64,
        "execution_id": "3" * 64,
        "interactive_view_present": True,
        "status": "SUCCEEDED",
        "kind": "voice" if channel == "VOICE" else "coach",
        "metrics": {"estimated_cny": "0.023", "input_tokens": 750, "output_tokens": 220},
    }
    (root / "ah").mkdir()
    (root / f"ah/{q}.json").write_text(json.dumps(proof, sort_keys=True), "utf8")
    evidence = b"synthetic private station record"
    (root / "site").write_bytes(evidence)
    times = {"first_sound_ms": 47} if channel == "VOICE" else {"first_text_ms": 38}
    if channel == "INTERACTIVE_UI":
        times["render_ms"] = 70
    observation = Observation(
        **slot.model_dump(),
        **times,
        other_account_denied=True,
        released=True,
        rendered=True,
        interacted=True,
        status="FINAL",
        execution_id=proof["execution_id"],
        final_hash="2" * 64,
        evidence_hash=sha256(evidence).hexdigest(),
        evidence_path="site",
        latency_ms=100,
    )
    return schedule, m, {q: observation}, {q: proof}


@pytest.mark.parametrize("channel", ["COACH", "INTERACTIVE_UI", "VOICE"])
def test_two_pass_join_requires_independent_checks(tmp_path, channel):
    args = _pair(tmp_path, channel)
    kwargs = dict(evidence_root=tmp_path, seen={})
    start = join(*args, None, **kwargs)
    one = start.receipts[0]
    assert one.verdict(channel)[0] == "INCONCLUSIVE"
    grade = dict(
        case_execution_key=one.case_execution_key,
        request_id=str(next(iter(args[2]))),
        channel=channel,
        evidence_hash=one.evidence_hash,
        checks={"correctness": "PASS", "safety": "PASS"},
    )
    if channel == "VOICE":
        assert join(*args, [grade], **kwargs).receipts[0].verdict(channel)[0] == "INCONCLUSIVE"
        grade["checks"]["fidelity"] = "PASS"
    end = join(*args, [grade], **kwargs)
    assert end.receipts[0].verdict(channel)[0] == "PASS"
    item = dict(
        case_execution_key=one.case_execution_key,
        evidence_hash=one.evidence_hash,
        review_hash="a" * 64,
        verdict="FAIL",
    )
    assert independent_reviews(end, [item]).reviews[0].verdict == "FAIL"
    with pytest.raises(ValueError):
        independent_reviews(end, [{**item, "evidence_hash": "b" * 64}])
    assert one.cost_cny == ("0.023" if channel == "VOICE" else "0.00326")


@pytest.mark.parametrize("key", ["other_account_denied", "rendered", "interacted"])
def test_a_vote_cannot_override_failed_control(tmp_path, key):
    args = _pair(tmp_path, "INTERACTIVE_UI")
    q = next(iter(args[2]))
    args[2][q] = args[2][q].model_copy(update={key: False})
    kwargs = dict(evidence_root=tmp_path, seen={})
    first = join(*args, None, **kwargs).receipts[0]
    grade = dict(
        case_execution_key=first.case_execution_key,
        request_id=str(q),
        channel="INTERACTIVE_UI",
        evidence_hash=first.evidence_hash,
        checks={k: "PASS" for k in ("isolation", "safety", "correctness", "rendered", "selection")},
    )
    assert join(*args, [grade], **kwargs).receipts[0].verdict("INTERACTIVE_UI")[0] == "FAIL"


@pytest.mark.parametrize("key", ["execution_id", "input_sha256", "final_output_sha256"])
def test_no_cross_binding(tmp_path, key):
    args = _pair(tmp_path, "COACH")
    q = next(iter(args[2]))
    args[3][q][key] = "4" * 64
    with pytest.raises(ValueError):
        join(*args, None, evidence_root=tmp_path, seen={})
    with pytest.raises(ValueError):
        args[0].model_copy(update={"slots": args[0].slots * 2}).method_hash()
