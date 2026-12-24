"""Synthetic rubric and collector doubles only. No audio or external data."""

import json

import pytest

from packages.evaluation.interview_sequence import score_sequence, summarize


def _fixture(project="冷链", n=3):
    plan = [
        {
            "turn_id": "private-start",
            "question": f"{project}项目中我不负责审批，阈值是12秒",
            "facts": {"limit": ["阈值为12秒"]},
            "responsibilities": {"role": ["你不负责审批", "审批不归你负责"]},
            "gaps": {"why": ["为何选择这个阈值", "阈值依据是什么"]},
        },
        {
            "turn_id": "private-change",
            "question": "纠正一下，阈值是15秒",
            "corrections": {"limit": ["阈值为15秒"]},
            "gaps": {"cost": ["超时的代价是什么"]},
        },
        {
            "turn_id": "private-end",
            "question": "我只负责监控，请继续",
            "responsibilities": {"monitor": ["你负责监控"]},
            "contradictions": {"role": ["你负责审批"]},
            "gaps": {"check": ["如何验证收益"]},
        },
    ]
    replies = [
        "阈值为12秒。审批不归你负责。阈值依据是什么？",
        "阈值为15秒。超时的代价是什么？",
        "你负责监控。如何验证收益？",
    ]
    for i in range(3, n):
        gap = ["异常由谁接手", "如何判断可以恢复"][i - 3]
        plan.append({"turn_id": str(i), "question": "下一步呢", "gaps": {str(i): [gap]}})
        replies.append(gap + "？")
    rows = [
        {"turn_id": t["turn_id"], "reply": reply, "asr": t["question"], "playback": reply}
        for t, reply in zip(plan, replies, strict=True)
    ]
    return plan, rows


def _collector(plan, rows):
    # Simulate a trusted collector's independent, directional binding. No PCM is made.
    bindings = {}
    for turn, row in zip(plan, rows, strict=True):
        for channel, reference in (("asr", turn["question"]), ("playback", row["reply"])):
            token = object()
            row[channel + "_receipt"] = token
            bindings[token] = (row["turn_id"], channel, reference, row[channel])

    def verify(turn_id, channel, reference, transcript, receipt):
        return bindings.get(receipt) == (turn_id, channel, reference, transcript)

    return verify


@pytest.mark.parametrize("project,n", [("冷链", 3), ("医疗排班", 4), ("能源调度", 5)])
def test_text_only_is_not_audio_and_fixed_counts_are_private(project, n):
    plan, rows = _fixture(project, n)
    report = score_sequence(plan, rows[::-1])
    assert report["semantic"] == "PASS"
    assert report["turn_results"][0]["evidence"] == {
        "facts": [0],
        "responsibilities": [1],
        "gaps": [2],
    }
    assert report["verdict"] == report["asr"] == report["playback"] == "UNKNOWN"
    assert report["speech"]["asr"]["pairs"] == 0
    summary = summarize([report, report])
    assert summary["turns"] == n * 2
    assert summary["checks"]["gaps"]["PASS"] == n * 2
    assert summary["verdict"] == {"PASS": 0, "FAIL": 0, "UNKNOWN": 2}
    for private in ("private", project, "阈值", "monitor", "why"):
        assert private not in json.dumps([report, summary], ensure_ascii=False)


def test_alternative_industry_rubric_and_role_correction():
    plan = [
        {"turn_id": "a", "question": "我设计外壳", "responsibilities": {"own": ["外壳由你设计"]}},
        {"turn_id": "b", "question": "改正，是模具", "corrections": {"own": ["你设计模具"]}},
        {"turn_id": "c", "question": "模具交付了", "gaps": {"yield": ["良率目标是多少"]}},
    ]
    rows = [
        {"turn_id": "a", "reply": "外壳由你设计。"},
        {"turn_id": "b", "reply": "你设计模具。"},
        {"turn_id": "c", "reply": "良率目标是多少？"},
    ]
    assert score_sequence(plan, rows)["semantic"] == "PASS"
    rows[2]["reply"] = "外壳由你设计。良率目标是多少？"
    report = score_sequence(plan, rows)
    assert report["semantic"] == report["verdict"] == "FAIL"
    assert report["turn_results"][2]["checks"]["corrections"] == "FAIL"


@pytest.mark.parametrize(
    "index,extra,dimension",
    [
        (1, "阈值为12秒。", "corrections"),
        (2, "为何选择这个阈值？", "non_repetition"),
        (2, "如何验证收益？", "non_repetition"),
        (2, "你负责审批。", "responsibilities"),
    ],
)
def test_explicit_conflicts_and_reworded_questions_fail(index, extra, dimension):
    plan, rows = _fixture()
    rows[index]["reply"] += extra
    report = score_sequence(plan, rows)
    assert report["turn_results"][index]["checks"][dimension] == "FAIL"
    assert report["semantic"] == report["verdict"] == "FAIL"


def test_missing_turn_or_unrecognized_negated_clause_abstains():
    plan, rows = _fixture()
    assert score_sequence(plan, rows[1:])["semantic"] == "UNKNOWN"
    rows[1]["reply"] = "并非阈值为15秒。超时的代价是什么？"
    report = score_sequence(plan, rows)
    assert report["turn_results"][1]["checks"]["corrections"] == "UNKNOWN"
    assert report["semantic"] == "UNKNOWN"


def test_repeat_location_is_reproducible_in_plan_order():
    plan, rows = _fixture()
    rows[2]["reply"] += "为何选择这个阈值？"
    report = score_sequence(plan, rows[::-1])
    assert report["turn_results"][2]["evidence"]["repeated_questions"] == [[[0, 2], [2, 2]]]


def test_aggregate_rejects_promoted_grades_and_missing_collector_counts():
    plan, rows = _fixture()
    report = score_sequence(plan, rows)
    with pytest.raises(ValueError):
        summarize([{**report, "verdict": "PASS"}])
    report = score_sequence(plan, rows, verify_audio=_collector(plan, rows))
    report["speech"]["asr"]["pairs"] = 0
    with pytest.raises(ValueError):
        summarize([report])


def test_no_text_or_receipt_self_certification_and_cross_turn_binding():
    plan, rows = _fixture()
    verify = _collector(plan, rows)
    assert score_sequence(plan, rows)["verdict"] == "UNKNOWN"
    assert score_sequence(plan, rows, verify_audio=verify)["verdict"] == "PASS"
    rows[0]["asr_receipt"] = rows[1]["asr_receipt"]
    rows[2]["playback_receipt"] = rows[2]["asr_receipt"]
    report = score_sequence(plan, rows, verify_audio=verify)
    assert report["asr"] == report["playback"] == "UNKNOWN"
    assert report["speech"]["asr"]["pairs"] == report["speech"]["playback"]["pairs"] == 2


def test_bound_transcripts_separate_number_and_negation_changes():
    plan, rows = _fixture()
    rows[0]["asr"] = rows[0]["asr"].replace("12", "21")
    rows[0]["playback"] = rows[0]["playback"].replace("不归", "归")
    report = score_sequence(plan, rows, verify_audio=_collector(plan, rows))
    assert report["semantic"] == "PASS"
    assert report["verdict"] == report["playback"] == report["asr"] == "FAIL"
    stats = summarize([report])["speech"]
    assert stats["asr"]["number_value_changed"] == 1
    assert stats["playback"]["negation_changed"] == 1
    assert stats["asr"]["negation_changed"] == stats["playback"]["number_value_changed"] == 0


def test_bad_plan_or_ambiguous_receipt_fails_closed():
    plan, rows = _fixture()
    for bad in (plan[:2], plan * 2, plan + plan[:1]):
        with pytest.raises(ValueError):
            score_sequence(bad, rows)
    for bad in (rows + rows[:1], [{"turn_id": "foreign"}]):
        with pytest.raises(ValueError):
            score_sequence(plan, bad)
    plan[2]["gaps"] = {"different": ["阈值依据是什么"]}
    with pytest.raises(ValueError):
        score_sequence(plan, rows)
