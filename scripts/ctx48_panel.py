"""Offline audit of a simulated panel. Never give the manifest to reviewers.

Trusted inputs: frozen complete assignments, canonical actor IDs, all authors
and an append-only event log in observation order. The dispatcher must serve
only the current anonymous ticket's bytes, verify their SHA-256 and persist a
lock before exposing the next round. This audit cannot detect omitted opens,
rewritten logs, aliases, shared reviewer context or a compromised manifest.

JSON protocol: authors is a nonempty list of IDs. assignments is a nonempty
list of {pair, left, right}. Each side is {reviewers, turns}, turns an ordered
list of {turn, ticket, sha256} numbered from 1. Tickets are globally unique
opaque presentation IDs.
ballots is a chronological list of {seq, source:"simulated", reviewer, ticket,
sha256, event:"open"|"lock"} starting at 1. Only lock adds score (integer
0..4). Keep each simulated reviewer in a separate context. Pass decoded JSON
with duplicate object keys rejected. Invalid audits raise ValueError.
"""

import re


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _fields(row, names):
    _require(type(row) is dict and row.keys() == set(names.split()), "invalid fields")


def _rows(value):
    _require(type(value) is list and value, "expected nonempty array")
    return value


def _id(value):
    _require(
        type(value) is str and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,95}", value),
        "invalid canonical ID",
    )
    return value


def _actors(value):
    actors = {_id(item) for item in _rows(value)}
    _require(len(actors) == len(value), "duplicate actor")
    return actors


def validate_review(assignments, ballots, authors, *, replicas=2) -> dict:
    """Return counts and manifest-ordered scores, never partial results."""
    _require(type(replicas) is int and replicas > 0, "invalid replica count")
    excluded = _actors(authors)
    pairs = set()
    reviewers = set()
    tickets = {}
    for item in _rows(assignments):
        _fields(item, "pair left right")
        pair = _id(item["pair"])
        _require(pair not in pairs, "duplicate pair")
        pairs.add(pair)
        seen = set()
        length = None
        for side in ("left", "right"):
            arm = item[side]
            _fields(arm, "reviewers turns")
            panel = _actors(arm["reviewers"])
            _require(len(panel) == replicas, "wrong replica count")
            _require(panel.isdisjoint(excluded), "author on panel")
            _require(panel.isdisjoint(seen), "twin exposure")
            seen.update(panel)
            reviewers.update(panel)
            turns = _rows(arm["turns"])
            _require(length is None or length == len(turns), "unaligned twins")
            length = len(turns)
            for turn, material in enumerate(turns, 1):
                _fields(material, "turn ticket sha256")
                _require(type(material["turn"]) is int and material["turn"] == turn, "turn order")
                ticket = _id(material["ticket"])
                _require(ticket not in tickets, "duplicate ticket")
                digest = material["sha256"]
                _require(
                    type(digest) is str and re.fullmatch("[0-9a-f]{64}", digest),
                    "invalid material digest",
                )
                tickets[ticket] = (pair, turn, panel, digest)

    pending = set()
    scores = {ticket: {} for ticket in tickets}
    locked = {}
    for index, row in enumerate(_rows(ballots), 1):
        _require(type(row) is dict, "invalid event")
        event = row.get("event")
        _require(event in ("open", "lock"), "invalid event")
        fields = "seq source reviewer ticket sha256 event"
        _fields(row, fields if event == "open" else fields + " score")
        _require(type(row["seq"]) is int and row["seq"] == index, "event order")
        _require(row["source"] == "simulated", "unverified review source")
        ticket = _id(row["ticket"])
        actor = _id(row["reviewer"])
        _require(ticket in tickets, "unknown ticket")
        pair, turn, panel, digest = tickets[ticket]
        _require(actor in panel and row["sha256"] == digest, "assignment mismatch")
        key = (ticket, actor)
        _require(actor not in scores[ticket], "already locked")
        if event == "open":
            _require(key not in pending, "duplicate open")
            if turn > 1:
                _require(locked.get((pair, turn - 1)) == 2 * replicas, "premature reveal")
            pending.add(key)
        else:
            _require(key in pending, "lock without open")
            score = row["score"]
            _require(type(score) is int and 0 <= score <= 4, "invalid score")
            pending.remove(key)
            scores[ticket][actor] = score
            locked[pair, turn] = locked.get((pair, turn), 0) + 1

    _require(all(len(values) == replicas for values in scores.values()), "missing ballot")
    return {
        "source": "simulated",
        "pairs": len(pairs),
        "reviewers": len(reviewers),
        "ballots": len(tickets) * replicas,
        "scores": scores,
    }
