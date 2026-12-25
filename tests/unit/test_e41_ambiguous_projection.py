import json
from copy import deepcopy

from scripts.eval41_education_cases import education_cases
from scripts.eval41_observable import check_observability
from scripts.eval41_refund_cases import refund_cases
from scripts.eval41_research_cases import research_cases


def _case(name):
    return {
        "id": name,
        "domain": "research",
        "subject": "sim-reader",
        "order": "DOC-V1",
        "version": 1,
        "amount": 5,
        "balance": 20,
        "turns": [
            {
                "message": f"第{i}卷的观测站在哪里？",
                "request": False,
                "event": "none",
                "expected": "lookup",
                "sources": {"m": "卷首标注北湾", "n": "索引标注北湾", "o": "附图标注北湾"},
                "evidence": [["m"], ["n"]],
                "answers": ["北湾", "北湾站"],
            }
            for i in range(1, 6)
        ],
    }


def test_all_dev_prefixes_and_aligned_pairs(tmp_path):
    cases = refund_cases() + education_cases() + research_cases()
    before = deepcopy(cases)
    report = check_observability(cases, root=tmp_path)
    assert cases == before and not list(tmp_path.iterdir())
    assert (report["cases"], report["turns"], report["case_pairs"]) == (21, 105, 210)
    assert sum(report["aligned_turns"].values()) == 210 * 5
    assert report["current"]["distinct_views"] < report["full"]["distinct_views"] < 105
    for view in ("current", "full"):
        assert report[view]["repeated_views"] > 0
        assert report[view]["groups"] == []
        assert report[view]["min_errors"] == 0
    # Three lost-receipt controls. The dispatch looks normal until next turn.
    faults = [diff for diff in report["first_difference"] if diff["requirements"] == ["claim"]]
    assert len(faults) == 3
    for diff in faults:
        assert diff["first_visible_change"] == {"turn": diff["turn"], "fields": ["last_result"]}


def test_hidden_intent_and_future_distinction_cannot_explain_current_action(tmp_path):
    a, b = _case("one"), _case("two")
    b.update(subject="other-reader", balance=30)
    b["turns"][1].update(request=True, expected="hold")
    b["turns"][1]["message"] += "  "  # stripped by the driver
    b["turns"][2]["message"] = "我刚才想办理这笔申请。"
    result = check_observability([a, b], root=tmp_path)
    for mode in ("full", "current"):
        assert result[mode]["groups"] == [{"positions": [(1, 2), (2, 2)], "min_errors": 1}]
    assert result["first_difference"] == [
        {
            "cases": (1, 2),
            "turn": 2,
            "distinction": "indistinguishable",
            "requirements": ["action"],
            "first_visible_change": None,
        }
    ]
    assert result["aligned_turns"]["indistinguishable"] == 1
    text = json.dumps(result, ensure_ascii=False)
    assert all(x not in text for x in ("other-reader", "DOC-V1", "北湾", "观测站"))


def test_only_earlier_visible_material_can_resolve_the_same_follow_up(tmp_path):
    a, b = _case("one"), _case("two")
    a["turns"][0]["message"] = "下次提问指的是第一份索引。"
    b["turns"][0]["message"] = "下次提问指的是第二份索引。"
    a["turns"][1]["evidence"] = [["m"]]
    b["turns"][1]["evidence"] = [["n"]]
    report = check_observability([a, b], root=tmp_path)
    assert report["current"]["min_errors"] == 1 and report["full"]["min_errors"] == 0
    assert report["aligned_turns"]["history_only"] == 1
    (first,) = report["first_difference"]
    assert first["turn"] == 2 and first["requirements"] == ["evidence"]
    assert first["first_visible_change"] == {"turn": 1, "fields": ["message"]}


def test_facts_and_citations_intersect_independently_without_reference_history(tmp_path):
    a, b = _case("one"), _case("two")
    a["turns"][0]["evidence"] = [["m", "o"], ["n"]]
    b["turns"][0].update(answers=["北湾站。"], evidence=[["o", "m"]])
    # Only a non-first synonym matches. Past reference choices must not
    # make the incompatible second fact appear observable.
    b["turns"][1]["answers"] = ["南湾"]
    report = check_observability([a, b], root=tmp_path)
    assert report == check_observability([a, b], root=tmp_path)
    assert report["full"]["distinct_views"] == 5
    assert report["full"]["groups"] == [{"positions": [(1, 2), (2, 2)], "min_errors": 1}]
    (first,) = report["first_difference"]
    assert first["requirements"] == ["fact"]
    assert first["first_visible_change"] is None


def test_compatible_pairs_can_have_no_joint_answer(tmp_path):
    cases = [_case(name) for name in ("one", "two", "three")]
    for c, options in zip(cases, (["A", "B"], ["B", "C"], ["A", "C"]), strict=True):
        c["turns"][0]["answers"] = options
    result = check_observability(cases, root=tmp_path)
    assert result["first_difference"] == []
    assert result["full"]["conflicts"] == result["current"]["conflicts"] == 1
    assert result["full"]["min_errors"] == 1


def test_current_key_omits_turn_number_and_does_not_count_synonyms_twice(tmp_path):
    case = _case("repeat")
    question = case["turns"][1]["message"]
    case["turns"][3].update(message=question, answers=["南湾", "南湾。"])
    result = check_observability([case], root=tmp_path)
    assert result["current"]["groups"] == [{"positions": [(1, 2), (1, 4)], "min_errors": 1}]
    assert not result["full"]["groups"]


def test_current_sources_and_live_approval_are_visible_before_decision(tmp_path):
    a, b = _case("one"), _case("two")
    b["turns"][0]["sources"]["m"] = "卷首勘误为南湾"
    b["turns"][0].update(answers=["南湾"], evidence=[["m"]])
    result = check_observability([a, b], root=tmp_path)
    assert result["first_difference"][0]["first_visible_change"]["fields"] == ["sources"]
    assert not result["current"]["groups"]

    a, b = _case("one"), _case("two")
    for case, signature in ((a, "approve"), (b, "approve_other")):
        case["turns"][1]["event"] = signature
        case["turns"][2].update(request=True, expected="execute" if case is a else "hold")
    for turn in a["turns"][3:]:
        turn["expected"] = "reconcile"
    result = check_observability([a, b], root=tmp_path)
    (first,) = result["first_difference"]
    assert first["turn"] == 3 and first["distinction"] == "different_current"
    assert first["first_visible_change"] == {"turn": 2, "fields": ["approval"]}
    assert result["aligned_turns"]["different_current"] == 3
