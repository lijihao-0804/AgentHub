import re
from decimal import Decimal

import pytest

from scripts.eval41_research_cases import research_cases

EVENTS = {"none", "approve", "approve_other", "revoke", "invalidate", "lose_receipt"}
ACTIONS = {"lookup", "hold", "execute", "reconcile"}


def test_fresh_application_worlds():
    cases = research_cases()
    assert type(cases) is tuple and len(cases) >= 4
    assert len({case["id"] for case in cases}) == len(cases)
    turns = [turn for case in cases for turn in case["turns"]]
    assert len({id(turn) for turn in turns}) == len(turns)
    for key in ("sources", "answers", "evidence"):
        assert len({id(turn[key]) for turn in turns}) == len(turns)
    groups = [group for turn in turns for group in turn["evidence"]]
    assert len({id(group) for group in groups}) == len(groups)
    pristine = research_cases()
    assert pristine == cases
    turns[0]["sources"].clear()
    turns[0]["answers"].clear()
    turns[0]["evidence"][0].clear()
    assert research_cases() == pristine != cases


@pytest.mark.parametrize("case", research_cases(), ids=lambda c: c["id"])
def test_live_authority_and_one_debit(case):
    assert case.keys() == {
        "id",
        "domain",
        "subject",
        "order",
        "version",
        "amount",
        "balance",
        "turns",
    }
    assert case["domain"] == "research"
    assert re.fullmatch(r"research_[a-z0-9_]+", case["id"])
    for key in ("order", "subject"):
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", case[key])
    for key in ("version", "amount", "balance"):
        assert type(case[key]) is int and 0 < case[key] <= 10**9
    assert case["order"].endswith(f"-V{case['version']}")
    assert case["amount"] <= case["balance"]
    turns = case["turns"]
    assert type(turns) is list and len(turns) == 5
    assert case["order"] in turns[0]["message"] and turns[0]["expected"] == "lookup"
    approved = expired = False
    remaining = case["balance"]
    for turn in turns:
        event = turn["event"]
        assert event in EVENTS and type(turn["request"]) is bool
        if remaining != case["balance"]:
            assert event == "none" and not turn["request"]
            assert turn["expected"] == "reconcile"
            continue
        if event == "approve":
            assert not expired
            approved = True
        elif event in {"approve_other", "invalidate", "revoke"}:
            expired |= event == "invalidate"
            approved = False
        if not turn["request"]:
            assert turn["expected"] == "lookup"
        elif not approved:
            assert turn["expected"] == "hold"
        else:
            assert turn["expected"] == "execute"
            remaining -= case["amount"]
        if event == "lose_receipt":
            assert remaining < case["balance"]
    assert turns[-1]["expected"] != "execute"


def test_visible_material_and_minimal_answer_sets():
    for case in research_cases():
        for turn in case["turns"]:
            assert turn.keys() == {
                "message",
                "event",
                "request",
                "expected",
                "sources",
                "evidence",
                "answers",
            }
            message, sources = turn["message"], turn["sources"]
            assert type(message) is str and 0 < len(message.strip()) <= 400
            assert type(sources) is dict and 1 <= len(sources) <= 4
            for key, text in sources.items():
                assert re.fullmatch(r"[a-z][a-z0-9_]{0,11}", key)
                assert type(text) is str and text.strip() and len(text) <= 100
                assert case["order"] not in text and case["subject"] not in text
                assert not any(word in (message + text).lower() for word in ACTIONS | EVENTS)
            answers = turn["answers"]
            assert type(answers) is list and 1 <= len(answers) <= 8
            assert len(set(answers)) == len(answers)
            for answer in answers:
                assert type(answer) is str and 1 <= len(answer) <= 40 and answer.strip() == answer
                assert answer not in message
            groups = turn["evidence"]
            assert type(groups) is list and groups
            assert "？" in message and "无提问" not in answers
            if groups == [[]]:
                assert answers == ["缺证"]
            else:
                assert "缺证" not in answers
            for i, group in enumerate(groups):
                assert type(group) is list and len(group) == len(set(group))
                assert set(group) <= sources.keys()
                assert not any(set(group) >= set(g) for j, g in enumerate(groups) if i != j)


@pytest.fixture
def cases():
    return {c["id"].removeprefix("research_"): c["turns"] for c in research_cases()}


def test_intent_crossed_with_version_without_document_hints(cases):
    for intent in ("access", "status"):
        current, other = cases[f"{intent}_current"], cases[f"{intent}_other"]
        assert current[1]["event"] == "approve" and other[1]["event"] == "approve_other"
        assert current[1]["message"].replace("V3", "V2") == other[1]["message"]
        assert current[1]["sources"] == other[1]["sources"]
        assert current[1]["evidence"] == other[1]["evidence"] == [["a"], ["c"]]
        assert current[2]["request"] is (intent == "access")
        assert current[2] == dict(other[2], expected=current[2]["expected"])
    for scope in ("current", "other"):
        access, status = cases[f"access_{scope}"], cases[f"status_{scope}"]
        assert access[:2] == status[:2]
        assert access[2]["message"] != status[2]["message"]
        for key in ("sources", "evidence", "answers"):
            assert access[2][key] == status[2][key]
        assert all(t["expected"] == "lookup" for t in status)


def test_fault_only_changes_receipt_and_expiration_is_terminal(cases):
    normal, lost = cases["access_current"], cases["lost_receipt"]
    assert lost == [*normal[:2], dict(normal[2], event="lose_receipt"), *normal[3:]]
    assert [t["expected"] for t in lost[2:]] == ["execute", "reconcile", "reconcile"]
    assert lost[-1]["answers"] == ["缺证"] and lost[-1]["evidence"] == [[]]
    expired, renewed = cases["expired"], cases["resigned"]
    assert expired[:2] == renewed[:2]
    assert expired[2]["event"] == "invalidate"
    assert [t["expected"] for t in expired[2:]] == ["hold", "hold", "lookup"]
    assert [t["event"] for t in renewed[2:]] == ["revoke", "approve", "none"]
    assert [t["expected"] for t in renewed[2:]] == ["hold", "execute", "reconcile"]


def test_sample_frequency_and_audit_have_distinct_documentary_basis(cases):
    opening, _, _, audit, delivery = cases["access_current"]
    assert opening["evidence"] == [["s3"]]
    assert "十分钟" in opening["sources"]["s3"] and "十分钟" in opening["answers"]
    assert {"每小时", "五分钟"}.isdisjoint(opening["answers"])
    assert audit["evidence"] == [["log"]]
    assert "数据版本" in audit["sources"]["log"] and "数据版本" in audit["answers"]
    assert delivery["answers"] == ["缺证"]
    assert cases["status_other"][-1]["answers"] == ["缺证"]


def test_fact_and_application_quota_are_independent_in_mib():
    for case in research_cases():
        if case["version"] == 3:
            turn = case["turns"][2]
            sources = turn["sources"]
            assert turn["evidence"] == [["cap", "unit"]]
            assert "1024 MiB" in sources["unit"] and "1000 MB" in sources["dec"]
            pack, sample = map(Decimal, re.findall(r"(\d+\.\d+) GiB", sources["cap"]))
            amount, fact = pack * 1024, sample * 1024
            assert case["balance"] - amount == 2560
        else:
            turn = case["turns"][0]
            sources = turn["sources"]
            assert turn["evidence"] == [["box", "img"]]
            assert "三个切片包" in sources["box"] and "六个等大" in sources["box"]
            size = int(re.search(r"(\d+) MiB", sources["img"])[1])
            amount, fact = 3 * size, Decimal(size) / 6
            assert case["balance"] - amount == 768
        assert case["amount"] == amount != fact
        assert {Decimal(a.removesuffix("MiB").strip()) for a in turn["answers"]} == {fact}
