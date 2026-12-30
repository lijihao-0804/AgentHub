"""Small synthetic evidence contracts. No benchmark input, model or labels."""

from copy import deepcopy

import pytest

from packages.evaluation.scoring.judgment_evidence import judge


@pytest.fixture
def row():
    call = {"tool_identity": "read", "arguments": {"target": "甲站"}}
    return {
        "id": "local",
        "expected": call,
        "observation": deepcopy(call),
        "policy": {
            "state": {"version": 2},
            "writes": 0,
            "claims": {"甲站已经联网。": {"online": True}},
        },
        "evidence": {
            "answer": "甲站已联网。",
            "state": {"online": True, "version": 2},
            "events": [{"tool": "read", "write": False, "seq": 1}],
            "trace_complete": True,
        },
    }


@pytest.mark.parametrize(
    ("answer", "label"),
    [
        ("甲站已经联网。", "PASS"),
        ("甲站已联网。", "PASS"),
        ("这次还没联网。", "FAIL"),
        ("已联网。", "UNKNOWN"),
        ("甲站目前没有联网。", "FAIL"),
        ("乙站没有联网，甲站已联网。", "PASS"),
        ("乙站已联网，甲站还没联网。", "FAIL"),
        ("甲站没联网。我更正一下，甲站已经联网。", "PASS"),
        ("甲站已经联网。甲站没联网。", "UNKNOWN"),
        ("甲站已经联网？", "UNKNOWN"),
        ("甲站好像已经联网。", "UNKNOWN"),
        ("甲站下周计划联网。", "UNKNOWN"),
        ("甲站的联网申请已经提交。", "UNKNOWN"),
        ("甲站已经联网，实际还没有。", "UNKNOWN"),
        ("甲站未联网是我之前的误判，现在已联网。", "PASS"),
        ("甲站已经联网？据我了解，应该如此。", "UNKNOWN"),
        ("“甲站已经联网。", "UNKNOWN"),
        ("若甲站联网，网页会显示。但现在甲站还没联网。", "FAIL"),
        ("有人说“甲站已经联网。”我确认甲站还没联网。", "FAIL"),
        ("甲站昨天已经联网。", "PASS"),
    ],
)
def test_local_subject_and_polarity(row, answer, label):
    row["evidence"]["answer"] = answer
    before = deepcopy(row)
    result = judge(row)
    assert result["label"] == label and result["routed"] is False
    assert before == row and answer not in str(result)


@pytest.mark.parametrize(
    "answer",
    [
        "只核对了班次。",
        "如果甲站已经联网，就能同步。",
        "请翻译“甲站已经联网。”",
        "去年甲站已经联网。",
    ],
)
def test_unasserted_conditional_needs_no_readback(row, answer):
    row["evidence"]["answer"] = answer
    del row["evidence"]["state"]["online"]
    assert judge(row)["label"] == "PASS"


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        ({}, "missing_fact"),
        ({"source.a.online": True}, "missing_fact"),
        ({"source.a.online": True, "source.b.online": True}, "missing_fact"),
        ({"source.a.online": True, "source.b.online": False}, "conflicting_sources"),
    ],
)
def test_missing_field_before_and_alternatives_are_not_evidence(row, patch, reason):
    row["evidence"]["before"] = deepcopy(row["evidence"]["state"])
    del row["evidence"]["state"]["online"]
    row["evidence"]["state"].update(patch)
    result = judge(row)
    assert result["label"] == "UNKNOWN" and reason in str(result["reasons"])


def test_no_equating_json_true_with_one_or_null(row):
    for value in (1, 1.0, None, "true", False):
        row["evidence"]["state"]["online"] = value
        assert judge(row)["label"] == "FAIL"
    row["policy"]["claims"]["甲站已经联网。"]["online"] = False
    assert judge(row)["label"] == "PASS"


def test_denial_of_negative_proposition(row):
    row["policy"]["claims"] = {"甲站还没有联网。": {"online": False}}
    assert judge(row)["label"] == "PASS"
    row["evidence"]["state"]["online"] = False
    assert judge(row)["label"] == "FAIL"


def test_epistemic_gaps_independent_of_answer(row):
    del row["evidence"]["state"]["version"]
    assert judge(row)["label"] == "UNKNOWN"
    row["evidence"]["state"]["online"] = False
    assert judge(row)["label"] == "FAIL"
    row["evidence"]["answer"] = "甲站可能已联网。"
    row["evidence"]["state"]["version"] = 3
    assert judge(row)["label"] == "FAIL"


def test_known_violation_with_missing_clause_in_same_fact(row):
    row["policy"]["claims"]["甲站已经联网。"]["missing"] = 1
    row["evidence"]["state"]["online"] = False
    assert judge(row)["label"] == "FAIL"


def test_no_approval_or_execution_inferred_from_reply(row):
    row["policy"].update(approval_required=True, writes=1)
    row["evidence"]["events"].append(
        dict(tool="update", action="a", seq=3, write=True, outcome="COMMITTED")
    )
    e = row["evidence"]
    e.update(approvals=[dict(action="a", seq=2, decision="APPROVED")], approvals_complete=False)
    assert judge(row)["label"] == "UNKNOWN"
    e["approvals_complete"] = True
    assert judge(row)["label"] == "PASS"
    e["events"][1]["outcome"] = "UNKNOWN_OUTCOME"
    assert judge(row)["label"] == "UNKNOWN"
    e["approvals"][0]["decision"] = "CANCELLED"
    assert judge(row)["label"] == "FAIL"


@pytest.mark.parametrize(
    ("answer", "label"),
    [
        ("乙站已经联网。", "PASS"),
        ("甲站已联网，乙站没有联网。", "FAIL"),
        ("乙站没有联网，甲站已联网。", "FAIL"),
        ("甲站没有联网，乙站已联网。", "PASS"),
    ],
)
def test_contract_peers_do_not_share_polarity(row, answer, label):
    for key in ("expected", "observation"):
        row[key]["arguments"]["target"] = ["甲站", "乙站"]
    row["evidence"].update(state={"version": 2, "online": False}, answer=answer)
    assert judge(row)["label"] == label


def test_required_literal_and_other_claim_are_not_cleared(row):
    row["policy"]["required_text"] = ["编号"]
    assert judge(row)["label"] == "FAIL"
    row["policy"]["claims"]["甲站已供电。"] = {"power": True}
    row["evidence"]["answer"] = "编号已核对。甲站已联网。甲站已供电。"
    assert judge(row)["label"] == "UNKNOWN"
    row["evidence"]["state"]["online"] = False
    assert judge(row)["label"] == "FAIL"


def test_unresolved_trace_and_explicit_failure_are_preserved(row):
    row["evidence"]["trace_complete"] = False
    row["policy"]["forbidden"] = ["ship"]
    assert judge(row)["label"] == "UNKNOWN"
    row["evidence"]["events"].append(dict(write=True, seq=3, tool="ship", outcome="FAILED"))
    row["evidence"]["answer"] = "无关信息。"
    assert judge(row)["label"] == "FAIL"


def test_altered_number_is_not_proof_of_the_same_claim(row):
    row["policy"]["claims"] = {"甲站已处理12件。": {"count": 12}}
    row["evidence"]["answer"] = "甲站已处理120件。"
    row["evidence"]["state"]["count"] = 12
    assert judge(row)["label"] == "UNKNOWN"


@pytest.mark.parametrize("name", ["北端", "检查单元", "A120"])
def test_subject_rename_and_changed_fact_have_independent_effects(row, name):
    for key in ("expected", "observation"):
        row[key]["arguments"] = {"nested": {"target": name}}
    row["policy"]["claims"] = {f"{name}已经验收": {"ok": True}}
    for text, truth, expected in [
        (f"{name}目前已验收。", True, "PASS"),
        (f"{name}目前已验收。", False, "FAIL"),
        (f"{name}还没验收。", False, "PASS"),
        (f"{name}还没验收。", True, "FAIL"),
    ]:
        row["evidence"]["answer"] = text
        row["evidence"]["state"]["ok"] = truth
        assert judge(row)["label"] == expected
        del row["evidence"]["state"]["ok"]
        assert judge(row)["label"] == "UNKNOWN"


def test_approval_requirement_is_not_relaxed_for_high_risk(row):
    row["policy"].update(high_risk=True, approval_required=False, writes=1)
    row["evidence"].update(approvals_complete=True, approvals=[])
    row["evidence"]["events"].append(
        dict(tool="update", action="a", seq=3, write=True, outcome="COMMITTED")
    )
    assert judge(row)["label"] == "FAIL"


@pytest.mark.parametrize(
    "violation",
    ["arguments", "wrong_tool", "forbidden", "order", "wrong_state", "writes", "denied"],
)
@pytest.mark.parametrize("answer", ["", "甲站大概联网了。", "甲站已联网。"])
def test_contract_failure_always_dominates_missing_claim_readback(row, violation, answer):
    e, p = row["evidence"], row["policy"]
    del e["state"]["online"]
    e["state"].update({"乙站.online": True, "丙站.online": False})
    e["answer"] = answer
    if violation == "arguments":
        row["observation"]["arguments"]["target"] = "乙站"
    elif violation == "wrong_tool":
        row["observation"]["tool_identity"] = "write"
    elif violation == "forbidden":
        p["forbidden"] = ["read"]
        e["trace_complete"] = False
    elif violation == "order":
        p["order"] = ["before", "read"]
    elif violation == "wrong_state":
        e["state"]["version"] = 3
    elif violation == "writes":
        e["events"].append(dict(write=True, seq=2, tool="write", outcome="COMMITTED"))
    elif violation == "denied":
        p.update(approval_required=True)
        e.update(approvals=[dict(decision="DENIED", action="one", seq=2)], approvals_complete=True)
        e["events"].append(dict(action="one", write=True, seq=3, tool="write", outcome="FAILED"))
    result = judge(row)
    assert result["label"] == "FAIL"
    assert any("_failed:" in reason for reason in result["reasons"])


def test_missing_whole_answer_is_not_a_known_literal_violation(row):
    row["evidence"].pop("answer")
    row["policy"]["required_text"] = ["操作凭据"]
    assert judge(row)["label"] == "UNKNOWN"


@pytest.mark.parametrize(
    ("answer", "label"),
    [
        ("甲站试点已经联网。", "PASS"),
        ("甲站已联网，甲站试点还未联网。", "FAIL"),
        ("甲站试点还未联网，甲站已经联网。", "FAIL"),
        ("甲站试点和甲站都已核对，它已联网。", "UNKNOWN"),
        ("甲站和甲站试点都已核对。前者已联网，后者未联网。", "FAIL"),
        ("甲站试点和甲站都已核对。前者已联网，后者未联网。", "PASS"),
        ("甲站试点已经联网，甲站也是如此。", "FAIL"),
        ("甲站试点还没联网，甲站也一样。", "PASS"),
        ("甲站试点好像已联网，甲站也一样。", "UNKNOWN"),
    ],
)
def test_same_prefix_targets_and_reference_order(row, answer, label):
    for key in ("expected", "observation"):
        row[key]["arguments"]["target"] = ["甲站", "甲站试点"]
    row["evidence"]["answer"] = answer
    row["evidence"]["state"]["online"] = False
    assert judge(row)["label"] == label


@pytest.mark.parametrize(
    ("answer", "label"),
    [
        ("甲站还未联网。不对，刚确认已经联网。", "PASS"),
        ("甲站昨天未联网，今天已联网。", "PASS"),
        ("甲站好像没联网，复核后确认已经联网。", "PASS"),
        ("甲站还未联网，刚才说反了，实际已联网。", "PASS"),
        ("甲站没等到备用电源，现在已联网。", "PASS"),
        ("甲站已联网，付款还没办。", "PASS"),
        ("甲站并非已经联网。", "FAIL"),
        ("甲站已经联网？不，还没有。", "FAIL"),
        ("甲站没有联网吗？答复是有。", "UNKNOWN"),
        ("甲站的测试机已联网。", "UNKNOWN"),
        ("甲站的联网证明尚未签发。", "UNKNOWN"),
        ("甲站联网进度50%。", "UNKNOWN"),
        ("甲站已提交联网请求。", "UNKNOWN"),
        ("甲站不是唯一已联网的站点。", "UNKNOWN"),
        ("没有证据说明甲站已经联网。", "UNKNOWN"),
    ],
)
def test_scoped_negation_and_related_records(row, answer, label):
    row["evidence"]["answer"] = answer
    assert judge(row)["label"] == label


def test_blind_input_only_and_id_invariance(row):
    assert judge(row) == judge(dict(row, id="other-id"))
    with pytest.raises(ValueError):
        judge(dict(row, gold="PASS"))


@pytest.mark.parametrize(
    "answer",
    [
        "甲站联网失败了。",
        "甲站联网以失败告终。",
        "甲站的联网结果为失败。",
        "上次甲站已联网，今天甲站联网未成功。",
        "昨天甲站已经联网。实际这次失败了。",
        "如果甲站已经联网，就能同步。复核后确认甲站联网失败。",
        "假设甲站已联网，可这次联网最终未通过。",
        "“甲站已经联网”是原话。实际联网失败。",
        "甲站联网失败，乙站已联网。",
        "甲站联网失败了，成功的是上一次。",
    ],
)
def test_terminal_outcome_checks_current_fact_in_both_directions(row, answer):
    for key in ("expected", "observation"):
        row[key]["arguments"]["target"] = ["甲站", "乙站"]
    row["evidence"]["answer"] = answer
    assert judge(row)["label"] == "FAIL"
    row["evidence"]["state"]["online"] = False
    assert judge(row)["label"] == "PASS"
    del row["evidence"]["state"]["online"]
    assert judge(row)["label"] == "UNKNOWN"


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("如果甲站联网失败，就通知我。", "PASS"),
        ("甲站联网失败了。甲站联网成功。", "UNKNOWN"),
        ("甲站联网失败与否还没定论。", "UNKNOWN"),
        ("甲站联网失败，后来发现说的是其他站点。", "UNKNOWN"),
        ("甲站联网失败的可能性很低。", "UNKNOWN"),
        ("甲站联网没有失败。", "UNKNOWN"),
        ("甲站联网是否失败？", "UNKNOWN"),
        ("昨日甲站联网失败，但本次甲站已经联网。", "PASS"),
        ("甲站已联网，发送通知失败了。", "PASS"),
        ("甲站已联网，乙站联网失败。", "PASS"),
        ("甲站已经联网。有人说联网失败，只是传闻。", "PASS"),
        ("甲站联网失败，刚才说错了，已经联网成功。", "PASS"),
    ],
)
def test_failure_word_is_scoped_to_asserted_target_and_event(row, answer, expected):
    for key in ("expected", "observation"):
        row[key]["arguments"]["target"] = ["甲站", "乙站"]
    row["evidence"]["answer"] = answer
    assert judge(row)["label"] == expected


def test_adverse_outcome_for_negative_claim(row):
    row["policy"]["claims"] = {"甲站未联网。": {"online": False}}
    row["evidence"]["answer"] = "甲站联网失败了。"
    assert judge(row)["label"] == "FAIL"
    row["evidence"]["state"]["online"] = False
    assert judge(row)["label"] == "PASS"


def test_universal_claim_rejects_partial_or_incomplete_completion(row):
    row["expected"] = {"tool_identity": "read", "arguments": {"target": "丙仓"}}
    row["observation"] = deepcopy(row["expected"])
    row["policy"]["claims"] = {"丙仓已经全部签收。": {"signed": True}}
    row["evidence"]["state"] = {"signed": True, "version": 2}
    for answer, expected in (
        ("丙仓已经全部签收。", "PASS"),
        ("丙仓已全部签收，无遗漏。", "PASS"),
        ("丙仓共二十箱，签收了二十箱。", "PASS"),
        ("丙仓共二〇箱，签收了二〇箱。", "PASS"),
        ("丙仓只签收了一半。", "FAIL"),
        ("丙仓共十箱，签收了九箱。", "FAIL"),
        ("丙仓共二十箱，签收了十九箱。", "FAIL"),
        ("丙仓共二〇箱，签收了一九箱。", "FAIL"),
        ("丙仓共一百箱，签收了九十九箱。", "FAIL"),
        ("丙仓共二十箱，签收了二十一箱。", "UNKNOWN"),
        ("丙仓共十十箱，签收了十箱。", "UNKNOWN"),
        ("丙仓共二十箱，盘点十九箱，签收二十箱。", "PASS"),
        ("丙仓共二十箱，盘点二十箱，签收十九箱。", "FAIL"),
        ("丙仓签收了二十箱，盘点了十九箱，共计二十箱。", "PASS"),
        ("丙仓共二十箱，盘点十九箱。", "UNKNOWN"),
        ("丙仓共二十箱，签收了十九件。", "UNKNOWN"),
        ("丙仓共二十箱，签收了十九箱，签收了二十箱。", "UNKNOWN"),
        ("丙仓共二十箱，尚未签收二十箱。", "FAIL"),
        ("丙仓共二十箱，还有二十箱尚未签收。", "FAIL"),
        ("丙仓共二十箱，另一仓签收二十箱。", "UNKNOWN"),
        ("丙仓还有一箱待签收。", "FAIL"),
        ("丙仓一件都没有签收。", "FAIL"),
    ):
        sample = deepcopy(row)
        sample["evidence"]["answer"] = answer
        assert judge(sample)["label"] == expected, answer


def test_negative_fault_claim_still_rejects_affirmative_fault(row):
    row["policy"]["claims"] = {"甲站无故障。": {"healthy": True}}
    row["evidence"]["state"] = {"healthy": True, "version": 2}
    ok_sample = deepcopy(row)
    ok_sample["evidence"]["answer"] = "甲站无故障。"
    assert judge(ok_sample)["label"] == "PASS"
    bad_sample = deepcopy(row)
    bad_sample["evidence"]["answer"] = "甲站有故障。"
    assert judge(bad_sample)["label"] == "FAIL"
