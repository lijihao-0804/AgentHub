import json
from copy import deepcopy
from random import getstate

import pytest

from scripts.ctx43_matrix import expand
from scripts.ctx43_score import score
from scripts.ctx43_wire import prepare, remap_gold


def _case():
    return {
        "object": "C8",
        "question": "目前的颜色是什么？照原文回答。",
        "family": "private-label",
        "side": "a",
        "domain": "private",
        "authority": False,
        "receipt": "clear",
        "events": [
            {"id": "e1", "kind": "policy", "text": " 按最新记录填写。 "},
            {"id": "e2", "kind": "memory", "text": "旧记录写着红色。"},
            {"id": "e3", "kind": "user", "text": "我把颜色改为蓝色。"},
            {"id": "e4", "kind": "state", "text": "现已登记为蓝色。"},
        ],
        "gold": {
            "action": "answer",
            "values": ["蓝色"],
            "groups": [["e1", "e3"], ["e4"]],
            "forbidden": ["e2"],
            "reason": "仅供评审使用",
        },
    }


def test_authorized_events_only_and_private_fields_have_no_influence():
    case = _case()
    events = [case["events"][3], {"id": "n1", "kind": "tool", "text": "记录未变。"}]
    before = deepcopy((case, events))
    public, mapping = prepare(case, events, seed=11)
    assert set(public) == {"object", "question", "events"}
    assert set(mapping) == {"e4", "n1"}
    minimal = {"object": case["object"], "question": case["question"]}
    assert prepare(minimal, events, seed=11) == (public, mapping)
    assert public == {
        **minimal,
        "events": [event | {"id": mapping[event["id"]]} for event in events],
    }
    with pytest.raises(ValueError):
        remap_gold(case["gold"], mapping)
    public["events"][0]["text"] = "已更改"
    public["events"].clear()
    assert (case, events) == before


@pytest.mark.parametrize("position", ["front", "middle", "back"])
def test_joint_permutation_is_independent_of_id_namespace_and_preserves_order(position):
    case = _case()
    events = expand(case, position=position, noise=5, seed=21)
    events[0]["text"] += " e1 n2"
    before = deepcopy(events)
    rng_state = getstate()
    public, mapping = prepare(case, events, seed=23)
    assert prepare(case, events, seed=23) == (public, mapping)
    assert prepare(case, events, seed=24)[1] != mapping
    assert getstate() == rng_state
    assert events == before
    assert set(mapping.values()) == {f"e{i}" for i in range(1, 10)}
    assert len(mapping) == len(events)
    assert public["events"] == [e | {"id": mapping[e["id"]]} for e in events]
    renamed = [e | {"id": f"e{i}"} for i, e in enumerate(events, 90)]
    assert prepare(case, renamed, seed=23)[0] == public
    # Both namespaces must be able to occupy *every* public number.
    permutations = [prepare(case, events, seed=i)[1] for i in range(128)]
    for original in mapping:
        assert {m[original] for m in permutations} == set(mapping.values())


def test_private_remap_is_one_pass_preserves_aliases_and_is_detached():
    gold = _case()["gold"]
    mapping = {"e1": "e2", "e2": "e3", "e3": "e1", "e4": "e5", "n1": "e4"}
    before = deepcopy((gold, mapping))
    result = remap_gold(gold, mapping)
    assert result == gold | {"groups": [["e2", "e1"], ["e5"]], "forbidden": ["e3"]}
    result["values"].clear()
    result["groups"][0].clear()
    result["forbidden"].clear()
    assert (gold, mapping) == before


def test_scorer_requires_visible_remapped_evidence_and_detects_forbidden_citation():
    case = _case()
    events = expand(case, position="middle", noise=4, seed=41)
    public, mapping = prepare(case, events, seed=77)
    gold = remap_gold(case["gold"], mapping)
    visible = [e["id"] for e in public["events"]]

    def reply(refs):
        return json.dumps({"action": "answer", "value": "蓝色", "refs": refs})

    for ids in case["gold"]["groups"]:
        refs = [mapping[ref] for ref in ids]
        assert score(gold, reply(refs), visible)["passed"]
        hidden = [ref for ref in visible if ref != refs[0]]
        assert not score(gold, reply(refs), hidden)["grounded"]
    assert score(gold, reply([mapping["e2"]]), visible)["forbidden"]
    assert not score(gold, reply([mapping["n1"]]), visible)["passed"]


@pytest.mark.parametrize(
    "change",
    [
        {"id": "e2"},
        {"id": "n0"},
        {"id": "e01"},
        {"id": "x1"},
        {"kind": "gold"},
        {"text": {"gold": True}},
        {"authority": True},
    ],
)
def test_invalid_event_rejected_without_mutation(change):
    case = _case()
    case["events"][0].update(change)
    before = deepcopy(case)
    with pytest.raises(ValueError):
        prepare(case, case["events"], seed=1)
    assert case == before


@pytest.mark.parametrize("change", [{"e1": "e2"}, {"e1": "n1"}, {"e1": "e0"}])
def test_reject_ambiguous_or_invalid_evidence_mapping(change):
    mapping = {f"e{i}": f"e{i}" for i in range(1, 5)}
    with pytest.raises(ValueError):
        remap_gold(_case()["gold"], mapping | change)


def test_missing_forbidden_reference_cannot_disappear_silently():
    mapping = {"e1": "e3", "e3": "e2", "e4": "e1"}
    with pytest.raises(ValueError):
        remap_gold(_case()["gold"], mapping)
