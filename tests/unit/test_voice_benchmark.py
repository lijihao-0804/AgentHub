"""Synthetic receipt tests. No ledger, model, live dataset or network required."""

import json
from copy import deepcopy
from uuid import UUID

import pytest

from packages.evaluation.voice_benchmark import build_benchmark
from packages.evaluation.voice_transcription import score_transcript

SEAL = "a" * 64


def _packet(n=10):
    binding = dict(
        manifest_hash=SEAL,
        voice_profile_hash="b" * 64,
        dataset_hash="c" * 64,
        evaluator_hash="d" * 64,
        build="e" * 40,
        agent_version_id=str(UUID(int=1)),
        experiment_id=str(UUID(int=2)),
        workspace_id=str(UUID(int=3)),
        count=n,
        executor="external-voice",
        split="HOLDOUT",
        purpose="HOLDOUT_VALIDATION",
        dataset_status="PUBLISHED",
        experiment_status="READY",
        run_status="CANCELLED",
        platform_case_results=0,
        exposure_index=1,
        used_exposures=1,
        max_exposures=1,
    )
    scores, cases = {}, {}
    for index in range(n):
        key = f"synthetic-{index}"
        mode = ("answer", "interview", "project")[index % 3]
        scores[key] = dict(
            id=key,
            expected=mode,
            actual=mode,
            outcome="SUCCEEDED",
            sha=f"{index + 1:064x}",
            topic="private fixture",
            listen_s=1,
            audio_ms=100.0,
            asr=score_transcript("缓存", "缓存"),
            tts=score_transcript("同步队列", "同步队列"),
        )
        cases[key] = dict(verdict="pass", evidence=f"{index + 100:064x}")
    return binding, SEAL, scores, cases


def test_only_project_bound_metadata_and_recomputed_counts():
    packet = _packet()
    original = deepcopy(packet)
    row = build_benchmark(*packet)
    assert original == packet
    assert row == dict(
        profile_hash="b" * 64,
        agent_version_id=str(UUID(int=1)),
        build="e" * 40,
        experiment_id=str(UUID(int=2)),
        dataset_hash="c" * 64,
        evaluator_hash="d" * 64,
        seal_id=SEAL,
        total=10,
        passed=10,
        failed=0,
        uncertain=0,
        errors=0,
        technical_total=4,
        technical_passed=4,
        route_correct=10,
        confusion=[[4, 0, 0, 0], [0, 3, 0, 0], [0, 0, 3, 0]],
        asr=dict(
            pairs=10,
            errors=0,
            chars=20,
            terms=10,
            term_hits=10,
            number_changed=0,
            negation_changed=0,
        ),
        tts=dict(
            pairs=10,
            errors=0,
            chars=40,
            terms=20,
            term_hits=20,
            number_changed=0,
            negation_changed=0,
        ),
        gate="within",
        reasons=[],
    )
    assert "private" not in json.dumps(row)
    assert all(type(v) is int for side in ("asr", "tts") for v in row[side].values())


def test_audited_verdict_and_route_have_independent_denominators():
    binding, seal, scores, cases = _packet()
    cases["synthetic-0"]["verdict"] = "error"
    cases["synthetic-3"]["verdict"] = "fail"
    cases["synthetic-6"]["verdict"] = "uncertain"
    scores["synthetic-0"] = {"id": "synthetic-0", "expected": "answer", "outcome": "FAILED"}
    scores["synthetic-1"]["actual"] = "answer"
    scores["synthetic-3"]["actual"] = "interview"
    scores["synthetic-6"]["actual"] = "project"
    scores["synthetic-8"]["tts"] = score_transcript("未取得回听", "")
    row = build_benchmark(binding, seal, dict(reversed(scores.items())), cases)
    assert row["confusion"] == [[1, 1, 1, 1], [1, 2, 0, 0], [0, 0, 3, 0]]
    assert row["route_correct"] == 6
    assert (row["technical_passed"], row["technical_total"]) == (1, 4)
    assert [row[k] for k in ("total", "passed", "failed", "uncertain", "errors")] == [
        10,
        7,
        1,
        1,
        1,
    ]
    assert (row["asr"]["pairs"], row["tts"]["pairs"]) == (9, 8)
    assert row["gate"] == "insufficient"
    assert set(row["reasons"]) == {"coverage", "failure", "accuracy", "uncertain", "route"}


@pytest.mark.parametrize("field", ["actual", "tts", "asr"])
def test_partial_coverage_cannot_be_within(field):
    packet = _packet()
    packet[2]["synthetic-2"][field] = None
    row = build_benchmark(*packet)
    assert row["total"] == 10
    assert row["gate"] == "insufficient" and row["reasons"] == ["coverage"]
    if field == "actual":
        assert row["confusion"][2][3] == 1
    else:
        assert row[field]["pairs"] == 9


def test_no_evidence_cannot_create_a_pair_or_hide_an_error():
    binding, seal, scores, cases = _packet(1)
    scores["synthetic-0"].update(actual="", asr=None, tts=None, outcome="FAILED")
    cases["synthetic-0"]["verdict"] = "error"
    row = build_benchmark(binding, seal, scores, cases)
    assert row["errors"] == row["technical_total"] == row["confusion"][0][3] == 1
    assert not any(row["asr"].values()) and not any(row["tts"].values())
    assert row["gate"] == "insufficient" and set(row["reasons"]) == {
        "sample",
        "coverage",
        "failure",
    }


def test_explicitly_missing_pair_is_not_zero_error_evidence():
    packet = _packet()
    packet[2]["synthetic-0"]["asr"] = {"available": False}
    row = build_benchmark(*packet)
    assert row["gate"] == "insufficient"
    assert row["asr"]["pairs"] == 9 and row["asr"]["chars"] == 18
    packet[2]["synthetic-0"]["asr"]["term_matches"] = 1
    with pytest.raises(ValueError):
        build_benchmark(*packet)


def test_sample_and_observed_route_boundaries():
    small = build_benchmark(*_packet(9))
    assert small["gate"] == "insufficient" and small["reasons"] == ["sample"]
    packet = _packet()
    packet[2]["synthetic-0"]["actual"] = "interview"
    row = build_benchmark(*packet)
    assert row["technical_passed"] == 4 and row["route_correct"] == 9
    assert row["gate"] == "review" and row["reasons"] == ["route"]


@pytest.mark.parametrize(
    ("verdict", "reason"), [("fail", "accuracy"), ("uncertain", "uncertain"), ("error", "failure")]
)
def test_one_nonpass_is_reviewable_even_with_all_diagnostic_pairs(verdict, reason):
    packet = _packet()
    packet[3]["synthetic-0"]["verdict"] = verdict
    row = build_benchmark(*packet)
    assert row["passed"] == 9 and row["technical_passed"] == 3
    assert row["gate"] == "review" and row["reasons"] == [reason]


def test_asr_corpus_cer_uses_reference_length_and_strict_five_percent():
    packet = _packet()
    scores = packet[2]
    scores["synthetic-0"]["asr"] = score_transcript("甲", "乙")
    scores["synthetic-1"]["asr"] = score_transcript("甲乙丙", "甲乙丙")
    row = build_benchmark(*packet)
    assert (row["asr"]["errors"], row["asr"]["chars"]) == (1, 20)
    assert row["gate"] == "within"
    scores["synthetic-0"]["asr"] = score_transcript("甲", "甲乙丙丁")
    row = build_benchmark(*packet)
    assert row["asr"]["errors"] == 3
    assert row["gate"] == "review" and row["reasons"] == ["transcript"]


@pytest.mark.parametrize("side", ["asr", "tts"])
def test_lexical_changes_count_pairs_not_occurrences(side):
    packet = _packet()
    packet[2]["synthetic-0"][side] = score_transcript("1 5", "15")
    packet[2]["synthetic-1"][side] = score_transcript("不允许没记录", "允许有记录")
    row = build_benchmark(*packet)
    assert row[side]["number_changed"] == row[side]["negation_changed"] == 1
    assert row["gate"] == "review" and "fidelity" in row["reasons"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("count", True),
        ("count", 9),
        ("count", 10.0),
        ("split", "DEV"),
        ("manifest_hash", "0" * 64),
        ("workspace_id", None),
        ("build", "f" * 64),
        ("build", "E" * 40),
        ("experiment_id", str(UUID(int=0))),
        ("agent_version_id", "not-a-uuid"),
        ("dataset_hash", "a" * 63),
        ("evaluator_hash", "b" * 64 + "\n"),
        ("voice_profile_hash", "G" * 64),
        ("run_status", "SUCCEEDED"),
        ("used_exposures", True),
        ("platform_case_results", False),
    ],
)
def test_reject_unbound_or_malformed_receipts(field, value):
    packet = _packet()
    packet[0][field] = value
    with pytest.raises(ValueError):
        build_benchmark(*packet)


@pytest.mark.parametrize(
    "change",
    [
        lambda s, c: s.pop("synthetic-2"),
        lambda s, c: c.pop("synthetic-2"),
        lambda s, c: s.update(other=s.pop("synthetic-2")),
        lambda s, c: s["synthetic-2"].update(id="synthetic-3"),
        lambda s, c: s["synthetic-2"].update(expected=None),
        lambda s, c: s["synthetic-2"].update(actual="unsupported"),
        lambda s, c: s["synthetic-2"].update(route_correct=1),
        lambda s, c: s["synthetic-2"].update(outcome="failed"),
        lambda s, c: c["synthetic-2"].update(verdict=True),
        lambda s, c: c["synthetic-2"].update(evidence="private fixture"),
        lambda s, c: c["synthetic-2"].update(passed=1),
    ],
)
def test_reject_id_drift_invalid_grades_and_supplied_numerators(change):
    packet = _packet()
    change(packet[2], packet[3])
    with pytest.raises(ValueError, match="Invalid voice benchmark"):
        build_benchmark(*packet)


@pytest.mark.parametrize(
    "patch",
    [
        {"version": "future"},
        {"available": 1},
        {"available": False},
        {"reference_chars": 0},
        {"actual_chars": 3},
        {"insertions": -1},
        {"substitutions": 1},
        {"char_errors": False},
        {"cer": float("nan")},
        {"term_matches": 2},
        {"term_matches": True},
        {"term_recall": False},
        {"number_changed": True},
        {"negation_matches": 1},
        {"term_reference": 3, "term_matches": 3, "term_actual": 3},
        {"number_actual": 1, "number_changed": 1},
        {"term_recall": 0.1},
    ],
)
def test_reject_impossible_or_inconsistent_pair_counts(patch):
    packet = _packet()
    packet[2]["synthetic-0"]["asr"].update(patch)
    with pytest.raises(ValueError):
        build_benchmark(*packet)
