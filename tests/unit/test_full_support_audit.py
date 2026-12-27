"""Offline checks for the dev-only support audit. No dataset needed."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks.public_rag import full_support_audit as audit

REFERENCE = Path(__file__).resolve().parents[2] / "docs/reviews/close30/musique-aggregate.json"


def _paragraph(idx, title, body, supporting):
    return {"idx": idx, "title": title, "paragraph_text": body, "is_supporting": supporting}


def _case():
    return {
        "answerable": True,
        "question_decomposition": [{}, {}],
        "question": "quartz",
        "paragraphs": [
            _paragraph(0, "Mineral", "quartz names Blue Lake", True),
            _paragraph(1, "Blue Lake", "rock", True),
            *[_paragraph(i, str(i), "sand", False) for i in range(2, 17)],
        ],
    }


def test_real_ranker_and_pairing():
    bridge = audit._bridge()
    case = _case()
    win = audit._evaluate(case, 0, bridge)
    # Swap labels only. Neither labels nor hop count can add a candidate to BM25.
    case["paragraphs"][1]["is_supporting"] = False
    case["paragraphs"][2]["is_supporting"] = True
    tie = audit._evaluate(case, 1, bridge)
    assert win["arms"]["bm25"]["support_f1"] == pytest.approx(2 / 3)
    assert win["arms"]["bridge"]["support_em"] == 1
    assert tie["arms"]["bridge"]["support_f1"] == 0.5
    lose = {"pool": 17, "arms": dict(zip(("bridge", "bm25"), win["arms"].values(), strict=True))}
    report = audit._summarize([win, tie, lose])
    assert report["paired_complete"] == {"wins": 1, "losses": 1, "ties": 1}
    assert "quartz" not in json.dumps(report)


def test_utf8_skip_and_full_coverage_with_noise():
    bridge = audit._bridge()
    pool = [
        bridge.Passage("a", "large", "甲" * 1400),
        bridge.Passage("b", "small", "汉字"),
        bridge.Passage("c", "noise", "small"),
    ]
    score = audit._score("demo", pool, {"b"}, bridge.budget_context)
    assert score["complete"] == 1 and score["support_em"] == 0
    assert score["support_f1"] == pytest.approx(2 / 3)
    missing = audit._score("demo", pool, {"a", "b"}, bridge.budget_context)
    assert missing["pre_complete"] == 1 and missing["complete"] == 0
    assert missing["support_f1"] == 0.5
    empty = audit._score("demo", [], {"b"}, bridge.budget_context)
    assert empty["bytes"] == 2 and empty["support_f1"] == 0


def test_budget_divergence_is_fatal():
    pool = [SimpleNamespace(key="1", title="X", body="small")]
    with pytest.raises(ValueError, match="budget mismatch"):
        audit._score(
            "demo", pool, {"1"}, lambda *_: ([], {"status": "ADMITTED", "evidence_bytes": 2})
        )


def test_group_transitivity_and_distractor_exclusion():
    def row(question, support):
        return {
            "question": question,
            "paragraphs": [
                _paragraph(0, "title", support, True),
                _paragraph(1, "other", "shared", False),
            ],
        }

    rows = [row("Ａ", "one"), row("a", "two"), row("b", " TWO "), row("c", "three")]
    assert audit._groups(rows) == [0, 0, 0, 3]


def test_wrong_source_rejected_before_parsing():
    with pytest.raises(ValueError, match="unmodified"):
        audit.run(Path(__file__))


def test_reference_totals_and_public_schema():
    ref = json.loads(REFERENCE.read_bytes())
    assert ref["dev_sha256"] == audit.DEV_SHA256
    assert ref["bridge_cohort_sha256"] == audit.COHORT_SHA256
    assert ref["policy"] == {"slots": 4, "utf8_cap": 4000, "weights": {"bm25": 0, "bridge": 0.8}}
    assert ref["paired_complete_bootstrap"]["groups"] == 528
    for name, n, before, after, wins, losses in (
        ("all", 2417, 348, 554, 261, 55),
        ("bridge_200", 200, 32, 47, 20, 5),
        ("2", 1252, 302, 467, 208, 43),
        ("3", 760, 45, 73, 40, 12),
        ("4", 405, 1, 14, 13, 0),
    ):
        group = ref[name] if name in ref else ref["by_hops"][name]
        assert group["n"] == sum(group["pool_sizes"].values()) == n
        assert group["bm25"]["complete"] == before
        assert group["bridge"]["complete"] == after
        assert group["paired_complete"] == {
            "wins": wins,
            "losses": losses,
            "ties": n - wins - losses,
        }
        for arm in ("bm25", "bridge"):
            assert group[arm]["max_bytes"] <= audit.CAP
    for arm, expected in (("bm25", 0.39135882735), ("bridge", 0.4185097622)):
        assert ref["all"][arm]["support_f1"] == pytest.approx(expected)
    assert all(
        s in ("MuSiQue-Ans v1.0 dev", audit.DEV_SHA256, audit.COHORT_SHA256) for s in _strings(ref)
    )


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def test_cli_verifies_everything_except_timing(monkeypatch, capsys):
    ref = json.loads(REFERENCE.read_bytes())
    ref["all"]["bm25"]["rank_us"]["p95"] += 10
    monkeypatch.setattr(audit, "run", lambda _: ref)
    monkeypatch.setattr(sys, "argv", ["audit", "dev.jsonl", "--check", str(REFERENCE)])
    audit.main()
    assert json.loads(capsys.readouterr().out) == ref
    ref["all"]["bm25"]["complete"] -= 1
    with pytest.raises(SystemExit, match="2"):
        audit.main()
