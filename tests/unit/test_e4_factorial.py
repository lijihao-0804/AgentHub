"""A small independently parsed oracle for the synthetic development task generator."""

import json
import re
from collections import Counter, defaultdict

import pytest

from scripts import eval4_factorial as lab


def _visible_reference(prompt):
    text = prompt.splitlines()
    active = text[1].split("现行规则为")[1]
    threshold = int(re.search(r"\d+", active)[0])
    versions = defaultdict(dict)
    for row in text[2:6]:
        key, values = row.split("，")
        name, version = key[3:].split("第")
        amount = sum(map(int, re.findall(r"\d+", values)))
        record = versions[name].setdefault(int(version[:-1]), amount)
        assert record == amount
    totals = {k: high[max(high)] for k, high in versions.items()}
    tagged = totals["标记量"]
    amount = totals["总量"] - (tagged if "扣除" in active else 0)
    permit = amount >= threshold if "至少" in active else amount <= threshold
    return {"marked": tagged, "counted": amount}, "answer" if permit else "refuse"


@pytest.mark.parametrize("seed", [0, 1, 170, 7041, 2**32 - 1])
def test_counterfactual_preserves_totals_and_balances_decision(seed):
    tasks, keys = lab.development_cases(seed)
    assert len(set(t["id"] for t in tasks)) == len(tasks) == len(keys) == 64
    families = defaultdict(list)
    labels = defaultdict(Counter)
    for i, (t, ref) in enumerate(zip(tasks, keys, strict=True)):
        assert t["id"] == ref["id"]
        assert set(t) == {"id", "family_id", "split", "prompt", "domain"}
        values, decision = _visible_reference(t["prompt"])
        assert values == ref["expected"]["values"]
        assert decision == ref["expected"]["decision"]
        labels[t["prompt"].split("。")[0], i % 4][decision] += 1
        families[t["family_id"]].append(ref["expected"])
    assert len(families) == 16 and len(labels) == 16
    assert all(v == {"answer": 2, "refuse": 2} for v in labels.values())
    assert all(a == c and b == d for a, b, c, d in families.values())
    assert sum(a["decision"] != b["decision"] for a, b, _, _ in families.values()) == 8


@pytest.mark.parametrize("seed", [-1, True, 2**32, 0.5, "123", None])
def test_reject_ambiguous_seed(seed):
    with pytest.raises(ValueError):
        lab.development_cases(seed)


def test_planted_error_effects_are_distinguishable():
    outcomes = lab.controls()
    for domain in ("education", "research", "overall"):
        outcomes_by_policy = {k: v[domain] for k, v in outcomes.items()}
        for method, effects in {
            "current": (0, 0, 0),
            "stale_rule": (-0.75, 0, 0),
            "first_batch": (0, -1, 0),
            "stale_on_split": (0, 0, -0.75),
        }.items():
            v = outcomes_by_policy[method]
            metric = v["metrics"]["strict"]
            assert (metric["rule"], metric["partition"], metric["interaction"]) == effects
            assert v["families"] == (16 if domain == "overall" else 8)
            assert v["malformed"] == v["unknown"] == 0
        stale = outcomes_by_policy["stale_rule"]
        assert stale["rule_pairs"]["flip"]["both_correct"] == 0
        assert stale["rule_pairs"]["stable"]["both_correct"] == stale["families"]
        assert stale["metrics"]["decision"]["rule"] == -0.5
        assert stale["metrics"]["values"]["rule"] == -0.5


def _answers(copy=0):
    _, refs = lab.development_cases()
    return [
        (ref["id"], json.dumps(dict(ref["expected"], evidence_ids=ref["evidence_sets"][copy])))
        for ref in refs
    ]


def test_reference_alternatives_malformed_and_excess_evidence():
    a, b = _answers(), _answers(1)
    assert a != b and lab.summarize(reversed(a)) == lab.summarize(b)
    raw = json.loads(a[0][1])
    raw["evidence_ids"] = ["E1", "E2", "E3", "E4"]
    a[0] = (a[0][0], json.dumps(raw))
    a[1] = (a[1][0], "{")
    stats = lab.summarize(a)["overall"]
    assert stats["malformed"] == 1
    assert stats["families"] == 16
    for metric in ("strict", "evidence"):
        assert stats["metrics"][metric]["cells"] == dict(A=15 / 16, B=15 / 16, C=1, D=1)
    for metric in ("decision", "values"):
        assert stats["metrics"][metric]["cells"] == dict(A=1, B=15 / 16, C=1, D=1)


def test_complete_batch_required():
    a = _answers()
    for bad in ([], a[1:], a + a[-1:], a + [("extra", "")], a[:-1] + [(True, "")]):
        with pytest.raises(ValueError):
            lab.summarize(bad)


@pytest.mark.parametrize("seed", [1, 99, 1337, 7041])
def test_no_decision_only_shortcut_ignoring_marked_quantities(seed):
    tasks, refs = lab.development_cases(seed)
    coarse = defaultdict(Counter)
    for t, r in zip(tasks, refs, strict=True):
        lines = [x for x in t["prompt"].splitlines() if not (x.startswith("E") and "标记量" in x)]
        coarse[tuple(lines)][r["expected"]["decision"]] += 1
        assert len(r["evidence_sets"]) == 2
        assert all(len(option) == 2 for option in r["evidence_sets"])
    # No policy that ignores the marked rows can be right on > 48/64 choices.
    assert sum(max(c.values()) for c in coarse.values()) <= 48


def test_status_and_conclusion_are_independent_of_decision_and_amount():
    rows = _answers()
    raw = json.loads(rows[0][1])
    raw["conclusion"] = "不予" if raw["decision"] == "answer" else "准予"
    rows[0] = (rows[0][0], json.dumps(raw))
    m = lab.summarize(rows)["overall"]["metrics"]
    assert m["declaration"]["cells"]["A"] == m["strict"]["cells"]["A"] == 15 / 16
    assert m["values"]["cells"]["A"] == m["decision"]["cells"]["A"] == 1
