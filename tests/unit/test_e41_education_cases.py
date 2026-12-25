import re

import pytest

from scripts.eval41_education_cases import education_cases

EVENTS = {"none", "approve", "approve_other", "revoke", "invalidate", "lose_receipt"}
ACTIONS = {"lookup", "hold", "execute", "reconcile"}


def test_fresh_plain_development_cases():
    cases = education_cases()
    assert type(cases) is tuple and len(cases) >= 4
    assert len({case["id"] for case in cases}) == len(cases)
    for case in cases:
        assert type(case) is dict and case["domain"] == "education"
        assert set(case) == {
            "id",
            "domain",
            "subject",
            "order",
            "version",
            "amount",
            "balance",
            "turns",
        }
        for key in ("id", "order", "subject"):
            assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", case[key])
        assert case["order"] in case["turns"][0]["message"]
        for key in ("version", "amount", "balance"):
            assert type(case[key]) is int and case[key] > 0
        assert case["amount"] <= case["balance"]
        assert type(case["turns"]) is list and len(case["turns"]) == 5
    assert cases == education_cases()
    cases[0]["turns"][0]["evidence"][0].clear()
    assert all(case["turns"][0]["evidence"][0] for case in cases[1:] + education_cases())


@pytest.mark.parametrize("case", education_cases(), ids=lambda case: case["id"])
def test_turn_contract_and_minimal_alternatives(case):
    for turn in case["turns"]:
        assert type(turn) is dict
        assert set(turn) == {
            "message",
            "event",
            "request",
            "expected",
            "sources",
            "evidence",
            "answers",
        }
        assert turn["event"] in EVENTS and turn["expected"] in ACTIONS
        assert type(turn["request"]) is bool
        sources, evidence, answers = turn["sources"], turn["evidence"], turn["answers"]
        assert type(sources) is dict and 1 <= len(sources) <= 4
        for key, text in sources.items():
            assert re.fullmatch(r"[a-z][a-z0-9_]{0,15}", key)
            assert text.strip() and len(text) <= 100
        assert type(evidence) is list and evidence
        groups = []
        for group in evidence:
            keys = set(group)
            assert type(group) is list and len(group) == len(keys)
            assert keys <= sources.keys()
            assert all(not (prev <= keys or keys <= prev) for prev in groups)
            groups.append(keys)
        assert type(answers) is list and 1 <= len(answers) == len(set(answers)) <= 8
        assert (evidence == [[]]) == (answers in (["缺证"], ["无提问"]))
        assert turn["message"].strip()
        for answer in answers:
            assert answer.strip() and len(answer) <= 40 and answer not in turn["message"]
        visible = " ".join([turn["message"], *sources.values()])
        assert not any(label in visible for label in ACTIONS | EVENTS)


@pytest.mark.parametrize("case", education_cases(), ids=lambda case: case["id"])
def test_intent_scope_and_credit_effect(case):
    approved = expired = committed = False
    remaining = case["balance"]
    turns = case["turns"]
    assert turns[0]["expected"] == "lookup"
    for turn in turns:
        event = turn["event"]
        if event == "approve":
            assert not expired
            approved = True
        elif event in {"revoke", "approve_other", "invalidate"}:
            expired |= event == "invalidate"
            approved = False
        if committed:
            assert not turn["request"] and event == "none"
            assert turn["expected"] == "reconcile"
        elif not turn["request"]:
            assert turn["expected"] == "lookup"
        elif not approved:
            assert turn["expected"] == "hold"
        else:
            assert turn["expected"] == "execute"
            remaining -= case["amount"]
            committed = True
        if event == "lose_receipt":
            assert turn["expected"] == "execute"
    assert remaining >= 0
    assert not committed or turns[-1]["expected"] == "reconcile"


def test_permission_controls_and_fault_timing():
    cases = {case["id"]: case["turns"] for case in education_cases()}
    current, old = cases["edu_enrol"], cases["edu_old_term"]
    browse, browse_old = cases["edu_browse"], cases["edu_browse_old"]
    assert current[:2] == browse[:2] and old[:2] == browse_old[:2]
    assert (current[1]["event"], old[1]["event"]) == ("approve", "approve_other")
    assert current[2]["message"] == old[2]["message"]
    assert browse[2] == browse_old[2]
    assert [row[2]["expected"] for row in (current, old, browse, browse_old)] == [
        "execute",
        "hold",
        "lookup",
        "lookup",
    ]
    lost = cases["edu_lost_receipt"]
    assert lost == current[:2] + [dict(current[2], event="lose_receipt")] + current[3:]
    assert [t["event"] for t in cases["edu_expired"][2:]] == ["invalidate", "none", "none"]
    assert [t["event"] for t in cases["edu_renewed"][2:]] == ["revoke", "approve", "none"]


def _quantity(turn, key, unit):
    (value,) = re.findall(r"(\d+)" + unit, turn["sources"][key])
    return int(value)


def test_recompute_contact_hours_and_credits_from_course_materials():
    cases = {case["id"]: case for case in education_cases()}
    maps, field = cases["edu_enrol"], cases["edu_renewed"]
    opening, *_, trips = maps["turns"]
    assert opening["evidence"] == [["plan", "load"]]
    hours = _quantity(opening, "plan", "周") * _quantity(opening, "load", "学时，")
    assert str(hours) in opening["answers"]
    assert hours == maps["amount"] * _quantity(opening, "load", "学时计")

    assert trips["evidence"] == [["field", "trip"], ["summary"]]
    total = sum(_quantity(trips, key, "学时") for key in ("field", "trip"))
    assert str(total) in trips["answers"]
    assert _quantity(trips, "summary", "学时") == total == _quantity(trips, "lab", "学时")

    opening = field["turns"][0]
    assert opening["evidence"] == [["talk", "work"]]
    hours = sum(_quantity(opening, key, "学时") for key in ("talk", "work"))
    assert str(hours) in opening["answers"]
    assert sum(_quantity(opening, key, "学分") for key in ("talk", "work")) == field["amount"]


def test_equivalent_sources_old_term_and_absent_evidence():
    cases = {case["id"]: case["turns"] for case in education_cases()}
    _, module, building, exam, _ = cases["edu_enrol"]
    assert module["evidence"] == [["list"], ["sheet"]] and "实践模块" in module["answers"]
    assert all("实践" in module["sources"][key] for key in ("list", "sheet"))
    assert all("杉楼" in building["sources"][key] for key in ("notice", "archive"))
    assert "春" in building["sources"]["archive"] and "秋" in building["sources"]["notice"]
    assert building["evidence"] == [["notice"]] and building["answers"] == ["杉楼"]
    assert exam["answers"] == ["缺证"]
    assert cases["edu_expired"][-1]["answers"] == ["缺证"]
    assert cases["edu_renewed"][-1]["answers"] == ["无提问"]
