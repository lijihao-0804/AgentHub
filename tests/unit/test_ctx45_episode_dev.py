"""Public eight-turn DEV fixtures. No provider, execution or private inputs."""

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.ctx44_episode_review import audit
from scripts.ctx44_episode_schema import validate
from scripts.ctx44_session import _project, _receipt

_PATH = Path(__file__).parents[2] / "benchmarks/evaluation/context_episodes_v3.json"
_EPISODES = json.loads(_PATH.read_text(encoding="utf-8"))


def test_public_pair():
    assert len(_EPISODES) == 2
    assert {e["domain"] for e in _EPISODES} == {"research", "education"}


@pytest.mark.parametrize("episode", _EPISODES, ids=lambda e: e["domain"])
def test_literal_review_and_uncut_history(episode):
    validate(episode)
    result = audit(episode)
    assert result["steps"] == result["controls"]["positive"] == 8
    assert 22 <= result["records"] <= 30
    assert result["actions"] == {"answer": 4, "unknown": 2, "write": 1, "check": 1}
    assert result["conflicts"] == result["controls"]["resend"] == 1
    assert result["misses"] == 0

    scope = SimpleNamespace(workspace="dev", actor="session")
    rows, previous = [], []
    for turn, step in enumerate(episode["steps"], 1):
        updates = step["updates"]
        if turn == 8:
            updates = [_receipt(episode["object"], "pending", total_turns=8)]
        rows.extend({**vars(scope), **row} for row in updates)
        assert len(step["routes"]) == 1
        messages, visible = _project(
            records=rows,
            scope=scope,
            target=episode["object"],
            turn=turn,
            total_turns=8,
            question=step["question"],
            routes=step["routes"],
            arm="baseline",
            previous=previous,
            revoked=(),
        )
        assert visible == [row["id"] for row in rows]
        wire = json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode()
        assert len(wire) < 5000, (turn, len(wire))
        previous.append(step["gold"]["action"])


@pytest.mark.parametrize("episode", _EPISODES, ids=lambda e: e["domain"])
def test_conflict_needs_both_witnesses_and_grant_is_operation_specific(episode):
    steps = deepcopy(episode["steps"])
    conflict = next(
        step["gold"]
        for step in steps
        if step["gold"]["action"] == "unknown" and len(step["gold"]["refs"]) == 2
    )
    conflict["refs"].pop()
    with pytest.raises(ValueError, match="unsupported gap"):
        audit(dict(episode, steps=steps))

    steps = deepcopy(episode["steps"])
    grant = next(row for row in steps[6]["updates"] if row["slot"] == "授权")
    grant.update(value="同意查看目录", text="同意查看目录。")
    with pytest.raises(ValueError, match="wrong operation grant"):
        audit(dict(episode, steps=steps))
