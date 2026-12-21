"""Bridge observed Coach smoke probes to the platform's independent review packets.

Use only redacted answers to the fixed synthetic prompts. Give each reviewer
only packet(plan, reviewer). Send disputed items to the assigned adjudicator.
Keep the plan and raw reviews private. This gates a functional pilot only.
"""

from uuid import UUID

from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.evaluation.blind_review import AXES, Case, Plan, Review, resolve
from scripts.coach_teaching import cases, evaluate


def freeze(
    batch: dict,
    *,
    submitter: UUID,
    reviewers: tuple[UUID, UUID],
    adjudicator: UUID,
    nonce: UUID | None = None,
) -> Plan:
    if evaluate(batch)["decision"] != "needs_blind_review":
        raise ValueError("Independent review requires complete observed teaching checks.")
    split = batch["split"]
    digest = canonical_json_hash(batch)
    items = []
    for index, variant in enumerate(batch["variants"]):
        prior = {}
        for sample, row in zip(cases(split), variant["turns"], strict=True):
            body = sample["body"]
            prompt = body["input_text"]
            history = prior.setdefault(sample["session"], [])
            evidence = {
                "previous_turns": list(history),
                "current_context": {k: v for k, v in body.items() if k != "input_text"},
                "code_execution_available": False,
            }
            items.append(
                Case(
                    key=f"{digest}/{index}/{sample['case']}",
                    family=sample["session"],
                    prompt=prompt,
                    answer=row["reply"],
                    evidence=canonical_json(evidence),
                )
            )
            history.append({"user": prompt, "assistant": row["reply"]})
    return Plan(
        cases=tuple(items),
        submitter=submitter,
        reviewers=reviewers,
        adjudicator=adjudicator,
        **({"nonce": nonce} if nonce else {}),
    )


def score(
    batch: dict, plan: Plan, reviews: tuple[Review, ...], adjudication: Review | None = None
) -> dict:
    frozen = freeze(
        batch,
        submitter=plan.submitter,
        reviewers=plan.reviewers,
        adjudicator=plan.adjudicator,
        nonce=plan.nonce,
    )
    if frozen.digest != plan.digest:
        raise ValueError("Plan or receipts changed after assignment.")
    labels = resolve(frozen, reviews, adjudication)
    rejects = {axis: sum(getattr(v, axis) == "REJECT" for v in labels.values()) for axis in AXES}
    return {
        "passed": not any(rejects.values()),
        "plan_hash": frozen.digest,
        "cases": len(labels),
        "rejections": rejects,
    }
