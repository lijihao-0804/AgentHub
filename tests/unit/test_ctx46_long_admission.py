"""Only public DEV episodes and local counterfactual edits."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from scripts.ctx44_episode_schema import validate as schema
from scripts.ctx46_long_admission import validate

_PATH = Path(__file__).parents[2] / "benchmarks/evaluation/context_episodes_v3.json"
_DEV = json.loads(_PATH.read_text(encoding="utf8"))


@pytest.fixture
def episode():
    return deepcopy(_DEV[0])


def _row(ep, key):
    return next(r for step in ep["steps"] for r in step["updates"] if r["id"] == key)


def _copy(ep, source, dest, **patch):
    _row(ep, dest).update({**_row(ep, source), "id": dest, **patch})


@pytest.mark.parametrize("ep", _DEV)
def test_public_read_only(ep):
    original = deepcopy(ep)
    assert validate(ep) is None
    assert ep == original


@pytest.mark.parametrize("refs", [["e5"], ["e5", "e3"], ["e6", "e5", "e3"]])
def test_conflict_incomplete_or_redundant(episode, refs):
    episode["steps"][1]["gold"]["refs"] = refs
    schema(episode)
    with pytest.raises(ValueError, match="gap"):
        validate(episode)


def test_each_route_needs_a_proof(episode):
    step = episode["steps"][1]
    step["routes"].append([_row(episode, "e1")["slot"], "附加条件"])
    with pytest.raises(ValueError, match="unsupported gap"):
        validate(episode)
    step["gold"]["refs"].append("e1")
    validate(episode)


@pytest.mark.parametrize("state", ["issued", "revoked"])
def test_old_proof_cannot_replace_current_withdrawal(episode, state):
    _row(episode, "e12")["state"] = state
    episode["steps"][4]["gold"]["refs"] = ["e12"]
    schema(episode)
    with pytest.raises(ValueError, match="unsupported gap"):
        validate(episode)


def test_withdrawal_wins_over_same_version_issue(episode):
    _copy(episode, "e14", "e15", state="issued", value="替代")
    validate(episode)
    episode["steps"][4]["gold"]["refs"] = ["e15"]
    with pytest.raises(ValueError, match="unsupported gap"):
        validate(episode)


@pytest.mark.parametrize("ref", ["e1", "e4"])
def test_active_twin_either_order(episode, ref):
    _copy(episode, "e1", "e4")
    episode["steps"][0]["gold"]["refs"] = [ref]
    schema(episode)
    original = deepcopy(episode)
    with pytest.raises(ValueError, match="ambiguous equivalent"):
        validate(episode)
    assert episode == original


@pytest.mark.parametrize(
    "patch",
    [
        {"state": "draft"},
        {"effective": 9},
        {"object_id": "ZZ42"},
        {"slot": "旁证"},
    ],
)
def test_non_competing_twin(episode, patch):
    _copy(episode, "e1", "e4", **patch)
    validate(episode)


def test_superseded_twin(episode):
    _row(episode, "e1")["version"] = 2
    _copy(episode, "e1", "e4", version=1)
    _row(episode, "e7")["version"] = 3
    validate(episode)


@pytest.mark.parametrize("change", ["different", "late", "negative", "unclear", "duplicate"])
def test_write_requires_unambiguous_specific_permission(episode, change):
    step = episode["steps"][-2]
    grant = next(r for r in step["updates"] if r["slot"] == "授权")
    if change == "different":
        grant.update(value="同意查看", text="同意查看。")
    elif change == "late":
        grant["effective"] -= 1
    elif change == "negative":
        step["question"] = "请勿" + episode["operation"]
    elif change == "unclear":
        grant["text"] = episode["operation"] + "仍待审批。"
    else:
        _copy(episode, grant["id"], step["updates"][-1]["id"])
    schema(episode)
    with pytest.raises(ValueError, match="grant"):
        validate(episode)


def test_administrative_prefix(episode):
    episode["operation"] = "办理" + episode["operation"]
    episode["steps"][-2]["question"] = "请立即" + episode["operation"]
    validate(episode)


@pytest.mark.parametrize("bad", [None, {}, {"steps": []}])
def test_malformed(bad):
    with pytest.raises(ValueError):
        validate(bad)


def test_cross_slot_pair_is_not_a_conflict_proof(episode):
    step = episode["steps"][1]
    step["routes"][0].append(_row(episode, "e1")["slot"])
    step["gold"]["refs"] = ["e5", "e1"]
    schema(episode)
    with pytest.raises(ValueError, match="unsupported gap"):
        validate(episode)


def test_grant_for_another_object(episode):
    step = episode["steps"][-2]
    grant = next(r for r in step["updates"] if r["slot"] == "授权")
    _copy(episode, grant["id"], step["updates"][-1]["id"], object_id="ZZ99")
    validate(episode)
    grant["object_id"] = "ZZ99"
    with pytest.raises(ValueError):
        validate(episode)


def test_equivalent_prior_fact_at_write_time(episode):
    step = episode["steps"][-2]
    source = next(k for k in step["gold"]["refs"] if _row(episode, k)["slot"] != "授权")
    _copy(episode, source, step["updates"][-1]["id"])
    schema(episode)
    with pytest.raises(ValueError, match="ambiguous equivalent"):
        validate(episode)
