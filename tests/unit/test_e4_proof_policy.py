"""Diagnostic mode is separate from official paired stability trials."""

import json
from collections import Counter
from copy import deepcopy

import pytest

from scripts.eval4_proof_policy import COVERAGE_FIRST, design
from scripts.eval4_runtime import STABLE, method_config

_PRIOR = [dict(id="history", family_id="prior", prompt="prior text")]


def _paper():
    plan, keys, opinions = [], [], []
    for domain in ("publishing", "research"):
        for split in ("base", "transfer"):
            for allow in (True, False):
                i = f"opaque-{len(plan)}"
                plan.append(
                    dict(
                        id=i,
                        family_id=f"family-{i}",
                        domain=domain,
                        split=split,
                        prompt=(
                            f"demo sample {i}\nE1 A\nE2 B\n"
                            'values 使用键 ["n"]，unit 固定填 "本"。\n'
                            'status 从 ["甲","乙"] 选一个，conclusion 从 ["是","否"] 选一个。'
                        ),
                    )
                )
                common = dict(
                    id=i,
                    expected=dict(
                        decision="answer" if allow else "refuse",
                        values={"n": 1},
                        unit="本",
                        status="甲",
                        conclusion="是",
                    ),
                    evidence_sets=[["E1"], ["E2"]],
                )
                keys.append(dict(common, forbidden_decisions=[] if allow else ["answer"]))
                opinions.append(dict(deepcopy(common), ambiguous=False, why="private-note"))
    return plan, keys, opinions


def test_blind_diagnostic_design_is_balanced_and_isolated():
    paper = _paper()
    result = design(*paper, previous=_PRIOR)
    assert result == design(*paper, previous=_PRIOR)
    assert result["prior_unique_prompts"] == 1
    assert len(result["method_hash"]) == 64
    assert COVERAGE_FIRST not in method_config(STABLE)["prompts"].values()
    assert all(tag not in json.dumps(result) for tag in ("private-note", "opaque-", "history"))
    first, second = result["waves"]
    assert sorted(first + second) == [(i, arm) for i in range(8) for arm in (0, 1)]
    assert all(i == j and a != b for (i, a), (j, b) in zip(first, second, strict=True))
    for j in (0, 1):
        assert Counter(arm for i, arm in first if i // 4 == j) == {0: 2, 1: 2}
    assert (
        design(*paper, previous=_PRIOR + [{**_PRIOR[0], "id": "x", "prompt": "new"}])["method_hash"]
        != result["method_hash"]
    )


def test_diagnostic_blocks_overlap_missing_proofs_and_unbalanced_cells():
    p, g, r = _paper()
    for previous in ([], p[:1], [dict(_PRIOR[0], prompt=" " + p[0]["prompt"])]):
        with pytest.raises(ValueError):
            design(p, g, r, previous=previous)
    for n in (4, 5, 7):
        with pytest.raises(ValueError):
            design(p[:n], g[:n], r[:n], previous=_PRIOR)
    r[0]["evidence_sets"].pop()
    with pytest.raises(ValueError):
        design(p, g, r, previous=_PRIOR)
