"""Recheck anonymous simulated votes on the frozen projection, before publishing.

The curator provides the assignment and source identities from a trusted log.
An offline replica can detect swapped projections or changed votes. It cannot
prove independence of the raters, or certify the existence of a human expert.
"""

from scripts.ctx43_blind import compare
from scripts.ctx43_panel import digest


def _require(ok):
    if not ok:
        raise ValueError("Invalid context review materials")


def _actor(value):
    _require(type(value) is str and value.isascii() and value.isalnum() and value.islower())
    return value


def attest(cases, records):
    _require(type(records) is list and type(cases) is list and len(records) == len(cases) > 0)
    tickets = set()
    owners = {}
    used = {}
    for c, r in zip(cases, records, strict=True):
        _require(
            type(r) is dict and r.keys() == {"ticket", "projection", "source", "author", "votes"}
        )
        _require(r["source"] == "simulated")
        owner = _actor(r["author"])
        family = c["family"]
        _require(owners.setdefault(family, owner) == owner)
        seen = used.setdefault(family, {owner})
        ticket = _actor(r["ticket"])
        _require(ticket not in tickets)
        tickets.add(ticket)
        projection = dict(
            ticket=ticket,
            events=[{k: e[k] for k in ("id", "kind", "text")} for e in c["events"]],
            object=c["object"],
            question=c["question"],
        )
        _require(digest(projection) == r["projection"])
        votes = r["votes"]
        _require(type(votes) is list and len(votes) in (2, 3))
        valid = 0
        for row in votes:
            _require(type(row) is dict and row.keys() == {"reviewer", "score", "decision"})
            person = _actor(row["reviewer"])
            _require(person not in seen)
            seen.add(person)
            _require(type(row["score"]) is int and row["score"] in range(5))
            decision = row["decision"]
            _require(
                type(decision) is dict
                and type(decision.get("refs")) is list
                and all(
                    type(k) is str and k in {e["id"] for e in c["events"]} for k in decision["refs"]
                )
            )
            valid += not compare([c], {ticket: 0}, [decision])
        _require(valid >= 2)
    return digest(records)
