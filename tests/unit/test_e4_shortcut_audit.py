"""Handwritten shape controls only. No datasets, model sessions or recorded responses."""

import json
import random
from collections import Counter
from copy import deepcopy

import pytest

from packages.evaluation import shortcut_audit as audit
from packages.evaluation.cross_domain import EXPANDED_EVIDENCE_DOMAINS


def _synthetic(sizes=(8, 8, 8, 8), cue="none"):
    plan, refs = [], []
    for d, size in enumerate(sizes):
        for j in range(size):
            yes = j % 2 == 0
            key = f"secret-task-{d}-{j:02}"
            # Different words have identical surface vectors in the negative control.
            token = "甲乙丙丁" if yes else "戊己庚辛"
            if not yes:
                token = {
                    "digits": "１２３４",
                    "lines": "甲\n丙丁",
                    "width": "字" * 32,
                    "punctuation": "。，；：",
                    "evidence": "甲\nE2 丁",
                }.get(cue, token)
            plan.append(
                {
                    "id": key,
                    "family_id": f"private-family-{d}-{j}",
                    "domain": EXPANDED_EVIDENCE_DOMAINS[d],
                    "split": "base" if j % 4 < 2 else "transfer",
                    "prompt": f"DO_NOT_EXPORT\nE1 {token}",
                }
            )
            refs.append(
                {
                    "id": key,
                    "expected": {
                        "decision": "answer" if yes else "refuse",
                        "values": {"private_field": 71 if yes else 90},
                        "unit": "private_unit",
                        "status": "secret_status",
                        "conclusion": "hidden_fact",
                    },
                    "evidence_sets": [["E1"]],
                    "forbidden_decisions": ["refuse" if yes else "answer"],
                }
            )
    return plan, refs


@pytest.mark.parametrize(
    ("cue", "feature"),
    [
        ("digits", "digits"),
        ("lines", "lines"),
        ("evidence", "lines"),
        ("width", "width"),
        ("punctuation", "punctuation"),
    ],
)
def test_surface_signal_requires_out_of_group_skill_and_adjusted_null(cue, feature):
    plan, refs = _synthetic((6, 8, 10, 12), cue)
    result = audit.audit_shortcuts(plan, refs)
    assert result["diagnostic_only"] and result["status"] == "REVIEW"
    assert result["coverage"]["scored_tasks"] == 36
    assert result["coverage"]["scored_domains"] == 4
    assert len(result["scores"]) == 2
    assert all(scores[feature] == 1 for scores in result["scores"].values())
    null = result["permutation"]
    assert null["p_adjusted"] == (1 + null["exceedances"]) / (1 + null["draws"])
    assert null["mc_tail_wilson95"][1] <= 0.05 and null["max_null_p95"] < 1


def test_identity_and_ordinal_signal_is_only_editorial_and_text_is_never_returned():
    plan, refs = _synthetic()
    originals = deepcopy((plan, refs))
    state = random.getstate()
    result = audit.audit_shortcuts(plan, refs)
    assert (plan, refs) == originals and random.getstate() == state
    assert result == audit.audit_shortcuts(plan, refs[::-1])
    assert result["status"] == "NO_FLAG"
    assert result["best"]["score"] == 0.5
    assert result["permutation"]["p_adjusted"] == 1
    assert result["permutation"]["mc_tail_wilson95"][1] == 1
    hints = result["editorial_metadata"]
    assert hints["editorial_only"] is True
    assert hints["unadjusted_rate_gaps"]["id_final_digit_parity"] == 1
    assert hints["unadjusted_rate_gaps"]["domain_order_parity"] == 1
    text = json.dumps(result, ensure_ascii=False, allow_nan=False)
    for secret in (
        "secret-task",
        "private",
        "hidden_fact",
        "secret_status",
        "DO_NOT_EXPORT",
        "甲乙丙丁",
        *EXPANDED_EVIDENCE_DOMAINS,
    ):
        assert secret not in text
    for i, (task, ref) in enumerate(zip(plan, refs, strict=True)):
        task["id"] = ref["id"] = f"renamed-{i}-x"
        task["prompt"] = "REPLACED_TEXT\nE1 甲丙戊庚"
        ref["expected"]["values"] = {"different": None}
    changed = audit.audit_shortcuts(plan, refs)
    assert changed["editorial_metadata"] != hints
    assert changed["scores"] == result["scores"]
    assert changed["permutation"] == result["permutation"]


def test_evidence_numbering_and_label_imbalance_cannot_score_as_surface_skill():
    plan, refs = _synthetic((5, 7, 9, 11))
    for task, ref in zip(plan, refs, strict=True):
        if ref["expected"]["decision"] == "answer":
            task["prompt"] = task["prompt"].replace("E1 ", "E10000_2 ")
            ref["evidence_sets"] = [["E10000_2"]]
    result = audit.audit_shortcuts(plan, refs)
    assert result["coverage"]["answer"] == 18
    assert result["status"] == "NO_FLAG"
    assert all(set(scores.values()) == {0.5} for scores in result["scores"].values())


def test_purges_shared_normalized_family_and_permutations_preserve_joint_layout():
    plan, refs = _synthetic()
    for i in range(8):
        plan[i]["family_id"] = f"Pair {i}"
        plan[i + 8]["family_id"] = f"ＰAIR  {i}"
    domains, families, vectors, y = audit._inputs(plan, refs)
    assert len(families) == 24
    folds, eligible = audit._folds(domains, families, vectors, y)
    assert len(eligible) == 4
    for i, mode, train, _, masks, _ in folds:
        assert all(not mask & ~train for mask in masks)
        assert not train & (1 << i)
        if i < 16:
            assert not train & (1 << (i ^ 8))
            if mode == 0:
                assert not train & ((1 << 16) - 1)
    shuffled = audit._shuffle(y, audit._blocks(plan, families), random.Random(18))
    assert shuffled != y
    assert shuffled[:8] == shuffled[8:16]

    def margins(labels):
        return Counter((t["domain"], t["split"], v) for t, v in zip(plan, labels, strict=True))

    assert margins(shuffled) == margins(y)


def test_permutation_reselects_joint_maximum_for_every_draw(monkeypatch):
    plan, refs = _synthetic()
    seen = []
    score = audit._scores

    def observe(*args):
        values = score(*args)
        seen.append(values)
        return values

    for i, t in enumerate(plan):
        t["prompt"] += "!" * (i % 3) + "5" * ((i % 2) ^ (i % 5 < 2))
    monkeypatch.setattr(audit, "_scores", observe)
    null = audit.audit_shortcuts(plan, refs)["permutation"]
    assert len(seen) == 1 + null["draws"] and all(len(v) == 8 for v in seen)
    threshold = max(seen[0])
    assert null["exceedances"] == sum(max(v) >= threshold for v in seen[1:])
    best = seen[0].index(threshold)
    assert null["exceedances"] > sum(v[best] >= threshold for v in seen[1:])


def test_domain_macro_gives_small_and_large_domains_equal_weight():
    plan, refs = _synthetic((4, 4, 4, 16), "digits")
    # No digit cue in the large domain. Its tied training neighbours predict one class.
    for t in plan[-16:]:
        t["prompt"] = "DO_NOT_EXPORT\nE1 甲乙丙丁"
    scores = audit.audit_shortcuts(plan, refs)["scores"]
    assert scores["leave_domain_out_purge_families"]["digits"] == pytest.approx(0.875)


def test_incomplete_or_immovable_designs_are_inconclusive():
    plan, refs = _synthetic((2,) * 8, "digits")
    result = audit.audit_shortcuts(plan, refs)
    assert result["best"]["score"] == 1 and result["status"] == "INSUFFICIENT_SUPPORT"
    plan, refs = _synthetic(cue="digits")
    for i, t in enumerate(plan):
        t["split"] = "base" if i % 2 else "transfer"
    result = audit.audit_shortcuts(plan, refs)
    assert result["coverage"]["exchangeable_tasks"] == 0
    assert result["status"] == "INSUFFICIENT_SUPPORT" and result["permutation"] is None
    for t in plan:
        t["family_id"] = "one-family"
    result = audit.audit_shortcuts(plan, refs)
    assert result["coverage"]["scored_tasks"] == 0 and result["best"] is None
    assert result["status"] == "INSUFFICIENT_SUPPORT"
    plan, refs = _synthetic()
    for r in refs[:8]:
        r["expected"]["decision"] = "answer"
        r["forbidden_decisions"] = ["refuse"]
    result = audit.audit_shortcuts(plan, refs)
    assert result["coverage"]["scored_tasks"] == 24
    assert result["coverage"]["scored_domains"] == 3
    assert result["status"] == "INSUFFICIENT_SUPPORT"
    for r in refs[8:]:
        r["expected"]["decision"] = "answer"
        r["forbidden_decisions"] = ["refuse"]
    result = audit.audit_shortcuts(plan, refs)
    assert result["status"] == "INSUFFICIENT_SUPPORT"
    assert result["best"] is result["permutation"] is None


@pytest.mark.parametrize(
    "break_input",
    [
        lambda p, r: p.pop(),
        lambda p, r: p[1].update(id=p[0]["id"]),
        lambda p, r: r[0].update(id=r[1]["id"]),
        lambda p, r: r[0].update(id="other"),
        lambda p, r: p[0].update(extra="secret"),
        lambda p, r: p[0].update(family_id="   "),
        lambda p, r: p[0].update(domain="secret"),
        lambda p, r: p[0].update(split="dev"),
        lambda p, r: p[0].update(prompt="E1 first\nE1 repeated"),
        lambda p, r: p[0].update(prompt="E1 control\x1ccharacter"),
        lambda p, r: p[0].update(prompt="E1 " + "x" * 4800),
        lambda p, r: p[0].update(prompt="E1 \ud800"),
        lambda p, r: r[0].update(evidence_sets=[["E9"]]),
        lambda p, r: r[1].update(evidence_sets=[["E1"], ["E1", "E2"]]),
        lambda p, r: r[0].update(evidence_sets=[("E1",)]),
        lambda p, r: r[0].update(forbidden_decisions=["answer"]),
        lambda p, r: r[0]["expected"].update(decision="allow"),
        lambda p, r: r[0]["expected"].update(values={"n": True}),
        lambda p, r: r[0]["expected"].update(values={1: 3}),
    ],
)
def test_invalid_inputs_fail_without_content(break_input):
    p, r = _synthetic(cue="evidence")
    break_input(p, r)
    with pytest.raises(ValueError, match="^Invalid shortcut audit inputs$"):
        audit.audit_shortcuts(p, r)


def test_requires_at_least_four_domains():
    with pytest.raises(ValueError):
        audit.audit_shortcuts(*_synthetic((8, 8, 8)))
