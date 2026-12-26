"""Synthetic only. The fixture also serves as an executable protocol example."""

from hashlib import sha256
from itertools import count

import pytest

from scripts.ctx48_panel import validate_review


def _example(replicas=2, rounds=2):
    pair = {"pair": "p"}
    events = []
    ids = count()
    for side in ("left", "right"):
        pair[side] = {"reviewers": [f"r{next(ids)}" for _ in range(replicas)], "turns": []}
    for turn in range(1, rounds + 1):
        for side in ("left", "right"):
            ticket = f"t{next(ids)}"
            digest = sha256(f"fixture {ticket}".encode()).hexdigest()
            pair[side]["turns"].append(dict(turn=turn, ticket=ticket, sha256=digest))
            for reviewer in pair[side]["reviewers"]:
                base = dict(source="simulated", reviewer=reviewer, ticket=ticket, sha256=digest)
                events.append(dict(base, seq=len(events) + 1, event="open"))
                events.append(dict(base, seq=len(events) + 1, event="lock", score=0))
    return [pair], events, ["writer"]


def test_complete_panel():
    assignments, events, authors = _example()
    events[1]["score"] = 4
    result = validate_review(assignments, events, authors)
    assert result == {
        "source": "simulated",
        "pairs": 1,
        "reviewers": 4,
        "ballots": 8,
        "scores": {
            "t4": {"r0": 4, "r1": 0},
            "t5": {"r2": 0, "r3": 0},
            "t6": {"r0": 0, "r1": 0},
            "t7": {"r2": 0, "r3": 0},
        },
    }
    assert validate_review(*_example(1, 1), replicas=1)["ballots"] == 2


@pytest.mark.parametrize("replicas", [0, -1, True, 2.0, 1, 3])
def test_replica_cardinality(replicas):
    with pytest.raises(ValueError):
        validate_review(*_example(), replicas=replicas)


@pytest.mark.parametrize("authors", [[], ["r3"], ["writer", "r1"], ["R1"], ["r1 "], "writer"])
def test_author_boundary(authors):
    manifest, log, _ = _example()
    with pytest.raises(ValueError):
        validate_review(manifest, log, authors)


@pytest.mark.parametrize("reviewers", [["r1", "r3"], ["r2", "r2"], ["r2", "replacement"]])
def test_twin_and_replica_isolation(reviewers):
    manifest, log, authors = _example()
    manifest[0]["right"]["reviewers"] = reviewers
    with pytest.raises(ValueError):
        validate_review(manifest, log, authors)


def test_barrier_checks_reveal_even_when_next_lock_is_late():
    manifest, log, authors = _example()
    log[7], log[8] = log[8], log[7]
    log[7]["seq"], log[8]["seq"] = 8, 9
    with pytest.raises(ValueError, match="premature reveal"):
        validate_review(manifest, log, authors)


@pytest.mark.parametrize(
    "change",
    [
        {"seq": 1},
        {"seq": 2.0},
        {"source": "human"},
        {"source": None},
        {"ticket": "t5"},
        {"ticket": "unknown"},
        {"reviewer": "r1"},
        {"reviewer": "r2"},
        {"sha256": "0" * 64},
        {"score": False},
        {"score": 1.0},
        {"score": -1},
        {"score": 5},
        {"side": "left"},
        {"event": "replace"},
    ],
)
def test_reject_substitution(change):
    manifest, log, authors = _example()
    log[1].update(change)
    with pytest.raises(ValueError):
        validate_review(manifest, log, authors)


def test_missing_or_replaced_vote():
    manifest, log, authors = _example()
    for truncated in ([], log[:-1], log[:-2], log[:8]):
        with pytest.raises(ValueError):
            validate_review(manifest, truncated, authors)
    for offset in (0, 1):
        log[14 + offset] = dict(log[12 + offset], seq=15 + offset)
    with pytest.raises(ValueError, match="already locked"):
        validate_review(manifest, log, authors)


def test_unmarked_open_and_relocking():
    manifest, log, authors = _example()
    with pytest.raises(ValueError, match="already locked"):
        validate_review(manifest, log + [dict(log[1], seq=17, score=3)], authors)
    del log[0]["source"]
    with pytest.raises(ValueError):
        validate_review(manifest, log, authors)


def test_alignment():
    manifest, log, authors = _example()
    with pytest.raises(ValueError, match="duplicate pair"):
        validate_review(manifest * 2, log, authors)
    turns = manifest[0]["right"]["turns"]
    turns.reverse()
    with pytest.raises(ValueError, match="turn order"):
        validate_review(manifest, log, authors)
    turns.reverse()
    turns.pop()
    with pytest.raises(ValueError, match="unaligned twins"):
        validate_review(manifest, log, authors)
    turns.append(dict(turns[0], turn=2))
    with pytest.raises(ValueError, match="duplicate ticket"):
        validate_review(manifest, log, authors)
