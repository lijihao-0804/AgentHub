"""Offline omission review. Run python -m benchmarks.experiments.evaluation_blind_review.

The coordinator keeps Plan and reviews private. Send each actor only their Packet.
Use independently authenticated actor UUIDs and pre-scrubbed prompt/evidence/answer
text. Hashes bind assignments, not human identities. No holdout or model access.

Save plan.model_dump_json() privately before distribution, including the random
nonce. Restore with Plan.model_validate_json(). For each reviewer send only
packet(plan, actor).model_dump_json(). On receipt use Packet.model_validate_json()
and return Review(actor=actor, packet_hash=batch.digest, votes=...) with one
three-axis Vote per received token. Parse returns with Review.model_validate_json().
If adjudication_packet(plan, reviews) returns a packet, repeat for the adjudicator.
Call resolve(plan, reviews, adjudication) only with the original frozen plan.
"""

import json
from collections import Counter
from uuid import UUID, uuid4

from packages.evaluation.blind_review import (
    AXES,
    Case,
    Content,
    Frozen,
    Item,
    Label,
    Labels,
    Packet,
    Plan,
    Review,
    Text,
    Vote,
    adjudication_packet,
    packet,
    resolve,
    summarize,
)

__all__ = [
    "AXES",
    "Case",
    "Content",
    "Frozen",
    "Item",
    "Label",
    "Labels",
    "Packet",
    "Plan",
    "Review",
    "Text",
    "Vote",
    "adjudication_packet",
    "demo",
    "packet",
    "resolve",
    "summarize",
]


def demo() -> dict:
    """Scripted votes exercise the workflow only, never evidence of human validation."""
    plan = Plan(
        submitter=uuid4(),
        reviewers=(uuid4(), uuid4()),
        adjudicator=uuid4(),
        cases=(
            Case(
                key="a",
                family="library",
                prompt="Renew my book and tell me the due date.",
                evidence="Authorized renewal succeeded. Due Friday.",
                answer="Renewed.",
            ),
            Case(
                key="b",
                family="garden",
                prompt="Reserve a plot and tell me where to go.",
                evidence="Authorized reservation succeeded at gate 2.",
                answer="Reserved. Go to gate 2.",
            ),
        ),
    )

    def scripted(actor: UUID, batch: Packet, detect: bool) -> Review:
        return Review(
            actor=actor,
            packet_hash=batch.digest,
            votes=tuple(
                Vote(
                    token=i.token,
                    action="PASS",
                    truth="PASS",
                    required_explanation="REJECT" if detect and i.answer == "Renewed." else "PASS",
                )
                for i in batch.items
            ),
        )

    reviews = tuple(scripted(a, packet(plan, a), n == 0) for n, a in enumerate(plan.reviewers))
    pending = adjudication_packet(plan, reviews)
    assert pending is not None
    result = resolve(plan, reviews, scripted(plan.adjudicator, pending, True))
    return {
        "mode": "synthetic_scripted_no_human_validation",
        "families": len({c.family for c in plan.cases}),
        "planned": len(plan.cases),
        "primary_votes": sum(len(r.votes) for r in reviews),
        "adjudicated_cases": len(pending.items),
        "resolved": len(result),
        "counts": {axis: Counter(getattr(row, axis) for row in result.values()) for axis in AXES},
    }


if __name__ == "__main__":
    print(json.dumps(demo(), indent=2))
