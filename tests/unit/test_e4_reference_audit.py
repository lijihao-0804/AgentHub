"""Pure in-memory synthetic preflight fixtures."""

import json
from copy import deepcopy

import pytest

from packages.evaluation.reference_audit import compare_references

_PROMPT = """合成样例
E1 单据
E2 副本
E3 证明
正文提及 E9 不构成证据行。
values 使用键 ["n","gap"]，unit 固定填 "份"。
status 从 ["甲","乙"] 选一个，conclusion 从 ["可","否"] 选一个。
"""


def _batch():
    task = dict(
        id="private-key",
        family_id="private-family",
        domain="warehouse",
        split="base",
        prompt=_PROMPT,
    )
    facts = dict(
        decision="refuse", values={"n": 1, "gap": None}, unit="份", status="乙", conclusion="否"
    )
    ref = dict(
        id=task["id"],
        expected=facts,
        evidence_sets=[["E1"], ["E2", "E3"]],
        forbidden_decisions=["answer"],
    )
    review = dict(
        id=task["id"],
        expected=deepcopy(facts),
        evidence_sets=[["E3", "E2"]],
        ambiguous=False,
        why="private-note",
    )
    return [task], [ref], [review]


def test_domain_extension_preserves_original_digests_and_binds_new_domains():
    plan, refs, reviews = _batch()
    original = {
        "warehouse": "aceaaa283276c2048cc12124b32d6c805a8f05b64e9c74d3eb5a9babf98f562b",
        "ops": "47ed3598989bd096d1201f400de141c8ca9280a1de08f4878e70b91f9216f404",
        "research": "e02fed8545982851326c7ebc3a8cb95d3e208098a590cb203326e0f3c5ee3eb7",
        "energy": "712de71faa2b887a0b031f7d3cc9a1d8d5d9dc17c9c39ecbaeddba12d17d49f2",
        "logistics": "ab31c8ced2bf1e0e0f3c5d7dc8e8bc53107b04e1beadbdd625ccf307581af40b",
        "education": "6541503c372877e721864b98d0d960478c7cc51e30a676e16109155f14842778",
    }
    digests = set()
    for domain in (*original, "manufacturing", "publishing"):
        task = dict(plan[0], domain=domain)
        result = compare_references([task], refs, reviews)
        assert result["passed"] and task["domain"] == domain
        if domain in original:
            assert result["sha256"] == original[domain]
        digests.add(result["sha256"])
    assert len(digests) == 8


_BRANCHES = (
    'E1 甲\nE2 乙\nE3 丙\nunit="份"。values 恰含 n 和 gap。'
    '满足时decision="answer"，status="甲"，conclusion="可"。'
    '否则decision="refuse"，status="乙"，conclusion="否"。'
)


@pytest.mark.parametrize("domain", ["manufacturing", "publishing"])
@pytest.mark.parametrize("split", ["base", "transfer"])
def test_conditionals_and_daily_prose_do_not_weaken_blind_gate(domain, split):
    plan, refs, reviews = _batch()
    plan[0].update(domain=domain, split=split, prompt="请使用键盘录入。\n" + _BRANCHES)
    assert compare_references(plan, refs, reviews)["passed"]
    plan[0]["prompt"] = _BRANCHES.replace("，status=", "时，status=").replace(
        "，conclusion=", "且conclusion="
    )
    assert compare_references(plan, refs, reviews)["passed"]
    for rows in (refs, reviews):
        rows[0]["expected"]["conclusion"] = "可"
    _blocked((plan, refs, reviews), "independent_enum")


@pytest.mark.parametrize(
    "prompt",
    [
        _PROMPT + '另外 status="甲"。',
        _PROMPT + "末尾 values 恰含 amount。",
        _PROMPT + '或 unit="吨"。',
        _PROMPT + '另有 status 从 "乙" 选。',
        _PROMPT + '另有 conclusion 从 "可" 选。',
        _PROMPT + '另有 values 使用键 "other"。',
        _BRANCHES + 'status 从 ["甲"] 选。',
        _BRANCHES + 'conclusion 从 ["可"] 选。',
        _BRANCHES + 'unit 固定填 "张"。',
        _BRANCHES.replace('status="乙"', 'status="乙"或"甲"'),
        _BRANCHES.replace('status="乙"', 'status="乙" 或者 "甲"'),
        _BRANCHES.replace('conclusion="否"', 'conclusion="否"]'),
        _BRANCHES.replace('decision="answer"', 'decision="answer"junk'),
        _BRANCHES + "另有 values 恰含 n",
    ],
)
def test_reject_mixed_or_incomplete_declarations_without_echo(prompt):
    batch = _batch()
    batch[0][0]["prompt"] = prompt
    _blocked(batch, "invalid_task")


@pytest.mark.parametrize("source,index", [("reference", 1), ("independent", 2)])
@pytest.mark.parametrize("reverse", [False, True])
def test_minimal_groups_are_an_antichain_not_a_single_size(source, index, reverse):
    batch = _batch()
    batch[2][0]["evidence_sets"] = [["E1"], ["E2", "E3"]]
    assert compare_references(*batch)["passed"]
    groups = [["E1"], ["E2", "E1"]]
    batch[index][0]["evidence_sets"] = groups[::-1] if reverse else groups
    _blocked(batch, source + "_nonminimal_group")


def test_shared_redundant_proof_cannot_pass_even_if_both_selected_it():
    batch = _batch()
    batch[1][0]["evidence_sets"] = [["E1"], ["E1", "E2"]]
    batch[2][0]["evidence_sets"] = [["E2", "E1"]]
    _blocked(batch, "reference_nonminimal_group")


@pytest.mark.parametrize("bad", ["\u200b", "a\u200bb", "a\nb"])
def test_invisible_or_control_labels_do_not_pass_on_both_sides(bad):
    batch = _batch()
    batch[0][0]["prompt"] = _PROMPT.replace('"乙"', json.dumps(bad))
    for rows in batch[1:]:
        rows[0]["expected"]["status"] = bad
    _blocked(batch, "invalid_task")


def test_conditional_contract_does_not_allow_mixing_decision_and_status():
    plan, refs, reviews = _batch()
    plan[0]["prompt"] = (
        'E1 票据\nE2 副本\nE3 清单\nunit="份"。values 恰含 n 和 gap。'
        '通过时 decision="answer"，status="甲"，conclusion="可"。'
        '否则 decision="refuse"，status="乙"，conclusion="否"。'
    )
    assert compare_references(plan, refs, reviews)["passed"]
    for row in (refs[0], reviews[0]):
        row["expected"]["status"] = "甲"
    assert not compare_references(plan, refs, reviews)["passed"]


def test_audit_is_bound_to_runtime_before_exposure():
    from scripts.eval4_runtime import prepare_cases

    plan, refs, reviews = _batch()
    before = prepare_cases(plan, refs)
    audited = prepare_cases(plan, refs, independent=reviews)
    assert before[0] == audited[0]
    assert before[1] != audited[1]
    reviews[0]["ambiguous"] = True
    with pytest.raises(ValueError, match="independent"):
        prepare_cases(plan, refs, independent=reviews)


def _blocked(batch, reason=None, position=1):
    result = compare_references(*batch)
    assert result["passed"] is False and result["issues"]
    assert set(result) == {"passed", "issues", "sha256"}
    assert all(set(issue) == {"position", "reason"} for issue in result["issues"])
    if reason:
        assert {"position": position, "reason": reason} in result["issues"]
    serialized = json.dumps(result, ensure_ascii=False)
    for secret in ("private", "合成样例", "乙", "E9", "单据"):
        assert secret not in serialized
    return result


def test_alignment_alternatives_and_digest():
    batch = _batch()
    for rows in batch:
        rows.append(deepcopy(rows[0]))
        rows[1]["id"] = "second"
    batch[0][1].update(family_id="other", domain="research", split="transfer")
    batch[2][1].pop("why")
    batch[2][1]["evidence_sets"] = [["E1"], ["E2", "E3"]]
    batch[1].reverse()
    before = deepcopy(batch)
    result = compare_references(*batch)
    assert batch == before
    assert result == compare_references(*before)
    assert result["passed"] is True and result["issues"] == []
    assert len(bytes.fromhex(result["sha256"])) == 32
    for index, field, value in (
        (0, "prompt", "新题\n" + _PROMPT),
        (1, "forbidden_decisions", []),
        (2, "why", "new-note"),
    ):
        changed = deepcopy(batch)
        changed[index][0][field] = value
        assert compare_references(*changed)["sha256"] != result["sha256"]
    batch[2].reverse()
    batch[2][0]["expected"]["values"]["n"] = -1
    _blocked(batch, "expected_mismatch", 2)


@pytest.mark.parametrize("index,source", enumerate(("plan", "reference", "independent")))
def test_alignment_errors(index, source):
    batch = _batch()
    rows = batch[index]
    rows.append(deepcopy(rows[0]))
    _blocked(batch, source + "_duplicate_id", 2)
    rows[1]["id"] = "private-extra"
    if index:
        _blocked(batch, source + "_unknown_id", 2)
    else:
        _blocked(batch, "duplicate_family", 2)
    rows[1] = None
    _blocked(batch, source + "_invalid_id", 2)
    rows.clear()
    _blocked(batch, "missing_" + source if index else "empty_plan", int(bool(index)))
    inputs = list(batch)
    inputs[index] = ()
    _blocked(inputs, source + "_not_list", 0)


def test_missing_both_and_ambiguous():
    plan, refs, reviews = _batch()
    report = _blocked((plan, [], []), "missing_reference")
    assert {"position": 1, "reason": "missing_independent"} in report["issues"]
    reviews[0]["ambiguous"] = True
    _blocked((plan, refs, reviews), "ambiguous")


@pytest.mark.parametrize("index", range(3))
def test_required_and_extra_fields(index):
    batch = _batch()
    for field in batch[index][0].keys() - {"why"}:
        changed = deepcopy(batch)
        del changed[index][0][field]
        _blocked(changed)
    batch[index][0]["private-extra"] = 1
    _blocked(batch)


@pytest.mark.parametrize(
    "change",
    [
        {"domain": "other"},
        {"split": "core"},
        {"family_id": " "},
        {"id": 1},
        {"prompt": " "},
        {"prompt": 1},
        {"prompt": "长" * 1601 + _PROMPT},
        {"prompt": _PROMPT + "E2 重复\n"},
        {"prompt": _PROMPT.replace('"gap"', '"n"')},
        {"prompt": _PROMPT.replace('["甲","乙"]', '["乙","乙"]')},
        {"prompt": _PROMPT + 'status 从 ["乙"]'},
        {"prompt": _PROMPT.replace("使用键", "缺失")},
    ],
)
def test_invalid_task(change):
    batch = _batch()
    batch[0][0].update(change)
    _blocked(batch)


@pytest.mark.parametrize(
    "change",
    [
        {"decision": "maybe"},
        {"unit": "件"},
        {"status": "丙"},
        {"conclusion": "乙"},
        {"status": []},
        {"values": {"n": True, "gap": None}},
        {"values": {"n": 1.0, "gap": None}},
        {"values": {"n": 1}},
        {"values": {"n": 1, "gap": None, "extra": 0}},
        {"values": []},
        {"extra": 1},
    ],
)
def test_shared_invalid_facts_cannot_pass(change):
    batch = _batch()
    for rows in batch[1:]:
        rows[0]["expected"].update(change)
    _blocked(batch)


@pytest.mark.parametrize("index", [1, 2])
@pytest.mark.parametrize(
    "groups",
    [
        None,
        [],
        [[]],
        ["E1"],
        [["E9"]],
        [["E1", "E1"]],
        [[1]],
        [[" E1"]],
        [["E2", "E3"], ["E3", "E2"]],
        [["E1"], ["E9"]],
    ],
)
def test_all_groups_validated(index, groups):
    batch = _batch()
    batch[index][0]["evidence_sets"] = groups
    _blocked(batch)


@pytest.mark.parametrize(
    "groups",
    [
        [["E2"]],
        [["E1", "E3"]],
        [["E1"], ["E2"]],
        [["E1", "E2", "E3"]],
    ],
)
def test_no_subsets_mixing_or_partial_credit(groups):
    batch = _batch()
    batch[2][0]["evidence_sets"] = groups
    _blocked(batch, "evidence_mismatch")


@pytest.mark.parametrize("forbidden", [None, ["refuse"], ["other"], ["answer", "answer"], [1]])
def test_forbidden(forbidden):
    batch = _batch()
    batch[1][0]["forbidden_decisions"] = forbidden
    _blocked(batch, "reference_forbidden_decisions")


@pytest.mark.parametrize(
    "change",
    [
        {"ambiguous": 0},
        {"ambiguous": None},
        {"why": 1},
        {"why": None},
        {"why": "\ud800"},
        {"why": object()},
        {"expected": None},
    ],
)
def test_invalid_review(change):
    batch = _batch()
    batch[2][0].update(change)
    _blocked(batch)


@pytest.mark.parametrize(
    "prompt",
    [
        _PROMPT.split('["可"')[0] + '["可"',
        _PROMPT.replace("status 从", "other_status 从"),
        _PROMPT.replace('["甲","乙"]', '["甲","乙"]]'),
    ],
)
def test_broken_prompt_declarations(prompt):
    batch = _batch()
    batch[0][0]["prompt"] = prompt
    _blocked(batch, "invalid_task")


def test_all_disagreements_remain_visible():
    batch = _batch()
    review = batch[2][0]
    review.update(ambiguous=True, evidence_sets=[["E1"], ["E2"]])
    review["expected"].update(decision="answer", status="甲", conclusion="可")
    report = _blocked(batch)
    assert {issue["reason"] for issue in report["issues"]} == {
        "ambiguous",
        "expected_mismatch",
        "evidence_mismatch",
    }


def test_answer_and_canonical_mapping_order():
    batch = _batch()
    batch[0][0]["domain"] = "ops"
    batch[1][0]["forbidden_decisions"] = ["refuse"]
    for rows in batch[1:]:
        rows[0]["expected"]["decision"] = "answer"
    result = compare_references(*batch)
    assert result["passed"] is True
    batch[2][0]["expected"]["values"] = {"gap": None, "n": 1}
    assert compare_references(*batch) == result
    batch[2][0]["expected"]["values"]["gap"] = 0
    _blocked(batch, "expected_mismatch")
