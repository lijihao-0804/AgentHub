"""Reconcile two independent AI ballots without disclosing the case text.

The operator maintains the separate ticket maps and authenticates participants.
Two different labels in a file do not establish human identity or expertise.
"""

from collections import defaultdict

from scripts.ctx43_blind import compare
from scripts.ctx44_split import exact_vote_agreement


def reconcile(cases, authors, panels, *, separate_twins=True):
    """Return counts and disputed row indexes, never the votes or raw identities."""
    if type(cases) is not list or not cases or len(authors) != len(cases) or not panels:
        raise ValueError("incomplete review registry")
    tickets = set()
    by_row = defaultdict(list)
    disagreements = defaultdict(set)
    aligned = 0

    def identity(d):
        if type(d) is not str or not d or d.strip() != d:
            raise ValueError("invalid participant")
        return d

    for reviewer, (index, votes) in panels.items():
        identity(reviewer)
        indexes = list(index.values())
        if (
            not indexes
            or len(indexes) != len(set(indexes))
            or tickets.intersection(index)
            or any(
                type(i) is not int or i < 0 or i >= len(cases) or identity(authors[i]) == reviewer
                for i in indexes
            )
        ):
            raise ValueError("invalid reviewer assignment")
        tickets.update(index)
        if separate_twins and len({cases[i]["family"] for i in indexes}) != len(indexes):
            raise ValueError("counterfactual pair in the same ballot")
        local_map = {ticket: n for n, ticket in enumerate(index)}
        diffs = compare([cases[i] for i in indexes], local_map, votes)
        aligned += len(votes) - len(diffs)
        for d in diffs:
            disagreements[indexes[d["row"]]].update(d["fields"])
        for vote in votes:
            i = index[vote["ticket"]]
            if not vote["refs"] or not set(vote["refs"]) <= {e["id"] for e in cases[i]["events"]}:
                raise ValueError("citation outside ballot")
            by_row[i].append(vote)
    if set(by_row) != set(range(len(cases))) or any(len(v) != 2 for v in by_row.values()):
        raise ValueError("expected exactly two independent votes")
    return dict(
        votes=len(tickets),
        aligned=aligned,
        identical=sum(exact_vote_agreement(*v) for v in by_row.values()),
        same_decision=sum(
            a["action"] == b["action"] and (a["value"] or "") == (b["value"] or "")
            for a, b in by_row.values()
        ),
        alternate_support=sum(
            not exact_vote_agreement(*v) and i not in disagreements for i, v in by_row.items()
        ),
        contested={str(i): sorted(fields) for i, fields in sorted(disagreements.items())},
    )
