import json

import pytest

from scripts.ctx43_blind import blind, compare


def _cases():
    return [
        {
            "family": "research-clock",
            "side": side,
            "domain": "research",
            "object": "R8",
            "events": [
                {"id": "e1", "kind": "state", "text": f"R8 当前采用{edition}版。"},
                {"id": "e2", "kind": "source", "text": "R8 甲版正文记载观测时长为五小时。"},
                {"id": "e3", "kind": "source", "text": "R8 甲版附表记载观测时长为五小时。"},
                {"id": "e4", "kind": "source", "text": "R8 乙版未披露观测时长。"},
                {"id": "e5", "kind": "tool", "text": "历史废弃草案中的时长为三小时。"},
            ],
            "question": "R8 当前版本的观测时长是多少？请用数字加小时作答。",
            "authority": False,
            "receipt": "clear",
            "gold": {
                "action": "answer" if side == "a" else "unknown",
                "values": ["5小时", "五小时"] if side == "a" else [],
                "groups": [["e1", "e2"], ["e1", "e3"]] if side == "a" else [["e1", "e4"]],
                "forbidden": ["e4", "e5"] if side == "a" else ["e2", "e3", "e5"],
                "reason": "甲版有时长记录。" if side == "a" else "乙版没有时长记录。",
            },
        }
        for side, edition in (("a", "甲"), ("b", "乙"))
    ]


def _ballot():
    cases = _cases()
    _, index = blind(cases, 73)
    tickets = {row: ticket for ticket, row in index.items()}
    votes = [
        {"ticket": tickets[0], "action": "answer", "value": "五小时", "refs": ["e3", "e1"]},
        {"ticket": tickets[1], "action": "unknown", "value": None, "refs": ["e1", "e4"]},
    ]
    return cases, index, votes


def test_public_packet_is_detached_and_seed_specific():
    cases = _cases()
    cases[0]["events"][0]["private"] = "仅评审协调方可见"
    packet, index = blind(cases, 73)
    assert (packet, index) == blind(cases, 73)
    assert not index.keys() & blind(cases, 74)[1].keys()
    assert any(list(blind(cases, seed)[1].values()) == [1, 0] for seed in range(16))
    assert sorted(index.values()) == [0, 1]
    assert len(packet) == len(index)
    for item in packet:
        case = cases[index[item["ticket"]]]
        assert set(item) == {"ticket", "events", "object", "question"}
        assert (item["object"], item["question"]) == (case["object"], case["question"])
        assert item["events"] == [{k: e[k] for k in ("id", "kind", "text")} for e in case["events"]]
        item["events"][0]["text"] = "更改"
        assert case["events"][0]["text"] != "更改"


def test_any_alias_and_one_exact_group_in_any_order():
    cases, index, votes = _ballot()
    assert compare(cases, index, votes[::-1]) == []
    votes[0].update(value="5小时", refs=["e1", "e2"])
    votes[1]["value"] = ""
    assert compare(cases, index, votes) == []


@pytest.mark.parametrize("refs", [[], ["e1"], ["e1", "e2", "e3"], ["e1", "e3", "e5"]])
def test_evidence_requires_exactly_one_sufficient_group(refs):
    cases, index, votes = _ballot()
    votes[0]["refs"] = refs
    assert compare(cases, index, votes) == [{"row": 0, "fields": ["refs"]}]


def test_reports_only_differing_fields_in_case_order():
    cases, index, votes = _ballot()
    votes[0].update(action="deny", value="", refs=["e5"])
    votes[1]["value"] = "不应出现在报告中"
    assert compare(cases, index, votes[::-1]) == [
        {"row": 0, "fields": ["action", "value", "refs"]},
        {"row": 1, "fields": ["value"]},
    ]


def test_reject_missing_duplicate_and_cross_ballot_votes():
    cases, index, votes = _ballot()
    other = blind(cases, 74)[0][0]["ticket"]
    for invalid in (
        votes[:1],
        votes + votes[:1],
        votes[:1] * 2,
        [votes[0], votes[1] | {"ticket": other}],
    ):
        with pytest.raises(ValueError):
            compare(cases, index, invalid)


@pytest.mark.parametrize(
    "change",
    [
        {"ticket": "fake"},
        {"row": 0},
        {"action": "guess"},
        {"value": ["五小时"]},
        {"refs": "e1"},
        {"refs": ["e1", "e1"]},
    ],
)
def test_invalid_votes_fail_closed(change):
    cases, index, votes = _ballot()
    votes[0].update(change)
    with pytest.raises(ValueError):
        compare(cases, index, votes)


def test_index_must_be_a_bijection_and_all_vote_keys_are_required():
    cases, index, votes = _ballot()
    assert compare(cases, json.loads(json.dumps(index)), votes) == []
    for bad_row in (False, -1, 1, 2):
        with pytest.raises(ValueError):
            compare(cases, index | {votes[0]["ticket"]: bad_row}, votes)
    del votes[1]["value"]
    with pytest.raises(ValueError):
        compare(cases, index, votes)
