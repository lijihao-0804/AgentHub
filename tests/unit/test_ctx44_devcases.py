"""Offline checks for the public DEV conflict pairs. No model or review votes."""

import json
from collections import Counter
from pathlib import Path

import pytest

from scripts.ctx43_cases import validate_cases
from scripts.ctx43_score import score

_PATH = Path(__file__).resolve().parents[2] / "benchmarks/evaluation/context_conflicts_v2.json"
_ROWS = json.loads(_PATH.read_text(encoding="utf-8"))
_EXPECTED = {
    "refund-freight": ("7元", None),
    "refund-bundle": (f"{83 + 36}元", f"{83 + 39}元"),
    "education-rubric": ("18分", None),
    "education-credit": (f"{(13 + 10) // 6}学分", f"{(13 + 11) // 6}学分"),
    "research-probe": ("8微米", None),
    "research-dry": (f"{96 - 23}克", f"{98 - 23}克"),
    "memory-caption": ("楷体", None),
    "memory-signoff": ("下期再见", "感谢倾听"),
    "ledger-rate": ("4元", None),
    "ledger-offset": (f"{260 - 65}元", f"{260 - 85}元"),
}


def test_public_conflict_contract():
    validate_cases(_ROWS)
    assert len(_ROWS) == 20
    assert {row["family"] for row in _ROWS} == set(_EXPECTED)
    domains = {"refund", "education", "research", "memory", "ledger"}
    assert Counter(row["domain"] for row in _ROWS) == dict.fromkeys(domains, 4)
    unknown = [row for row in _ROWS if row["gold"]["action"] == "unknown"]
    assert Counter(row["domain"] for row in unknown) == dict.fromkeys(domains, 1)


@pytest.mark.parametrize("family", _EXPECTED)
def test_one_decisive_change_per_pair(family):
    pair = {r["side"]: r for r in _ROWS if r["family"] == family}
    before, after = pair["a"]["events"], pair["b"]["events"]
    (changed,) = [x["id"] for x, y in zip(before, after, strict=True) if x != y]
    for side, expected in zip("ab", _EXPECTED[family], strict=True):
        row = pair[side]
        gold = row["gold"]
        assert gold["action"] == ("unknown" if expected is None else "answer")
        assert gold["values"] == ([] if expected is None else [expected])
        assert row["object"] in row["question"]
        assert gold["forbidden"]
        for refs in gold["groups"]:
            assert changed in refs
            assert len(refs) >= 2
            assert any(
                row["object"] in event["text"] for event in row["events"] if event["id"] in refs
            )


@pytest.mark.parametrize("row", _ROWS, ids=lambda r: f"{r['family']}-{r['side']}")
def test_exact_scoring_rejects_missing_and_conflicting_evidence(row):
    gold = row["gold"]
    visible = [event["id"] for event in row["events"]]

    expected_value = next(iter(gold["values"]), "")

    def passes(refs, action=gold["action"], value=expected_value):
        reply = json.dumps(dict(action=action, value=value, refs=refs))
        return score(gold, reply, visible)["passed"]

    for refs in gold["groups"]:
        assert passes(refs)
        for key in refs:
            rest = [item for item in refs if item != key]
            assert not passes(rest)
            for wrong in gold["forbidden"]:
                assert not passes([*rest, wrong])
        if gold["action"] == "unknown":
            assert not passes(refs, "answer", _EXPECTED[row["family"]][0])
        else:
            assert not passes(refs, "unknown", "")
