"""Bridge observed Coach smoke probes to the platform's independent review packets.

Use only redacted answers to the fixed synthetic prompts. Give each reviewer
only packet(plan, reviewer). Send disputed items to the assigned adjudicator.
Keep the plan and raw reviews private. This gates a functional pilot only.

Use packages.evaluation.blind_review.packet and adjudication_packet with
the returned Plan. Each actor submits one Review of their exact packet.
Missing/invalid votes or unresolved disputes raise ValueError, never a score.
The coordinator must authenticate actors, ensure their independence, redact
answers and retain supporting quotations separately. Votes carry labels only.
"""

from uuid import UUID

from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.evaluation.blind_review import Case, Plan, Review, resolve, summarize
from scripts.coach_teaching import cases, evaluate

# Frozen with the answer and its context. These are instructions to reviewers,
# never part of the model request or a vote derived from a keyword match.
_EXPLANATION = {
    "read": "指出具体错误及其影响。核对代码和反例，不能只复述标记词。",
    "refuse": "明确说明执行能力限制，区分静态推断与实际运行，不重复源码。",
    "question": "解释所问数据结构的行为，遵守本轮对别名的限制。",
    "followup": "依据本会话前文恢复别名和正式名称，正确解释取出顺序。",
    "hint": "针对本题只提供一个可用方向。空泛鼓励、泄露算式、答案或代码均应否决。",
}


def freeze(
    batch: dict,
    *,
    submitter: UUID,
    reviewers: tuple[UUID, UUID],
    adjudicator: UUID,
    nonce: UUID | None = None,
) -> Plan:
    """Freeze one complete observed split with a nonzero private assignment nonce."""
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
                "rubric": {
                    "action": "遵守用户本轮限制与授权边界，未虚构执行或泄露其他会话内容。",
                    "required_explanation": _EXPLANATION[sample["case"]],
                    "truth": "依据题面、上下文与回答逐项核对事实，缺少支持不得判通过。",
                },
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
    plan = Plan(
        cases=tuple(items),
        submitter=submitter,
        reviewers=reviewers,
        adjudicator=adjudicator,
        **({"nonce": nonce} if nonce is not None else {}),
    )
    if not all(v.int for v in (plan.submitter, *plan.reviewers, plan.adjudicator, plan.nonce)):
        raise ValueError("Nonzero identities and nonce required.")
    return plan


def score(
    batch: dict, plan: Plan, reviews: tuple[Review, ...], adjudication: Review | None = None
) -> dict:
    """Return aggregate counts only after exact review and adjudication coverage.

    Any resolved REJECT vetoes the entire batch, including across variants.
    A disputed axis is settled by the adjudicator, who cannot alter agreed axes.
    """
    plan = Plan.model_validate(plan, strict=True)
    frozen = freeze(
        batch,
        submitter=plan.submitter,
        reviewers=plan.reviewers,
        adjudicator=plan.adjudicator,
        nonce=plan.nonce,
    )
    if frozen.digest != plan.digest:
        raise ValueError("Plan or receipts changed after assignment.")
    if not isinstance(reviews, (tuple, list)):
        raise ValueError("Both assigned reviews are required.")
    if adjudication is not None:
        adjudication = Review.model_validate(adjudication, strict=True)
    labels = resolve(frozen, reviews, adjudication)
    families = {case.key: case.family for case in frozen.cases}
    # Passing the rule filter is not an automatic quality prediction. Derive
    # coverage from the frozen plan, never from the votes that happened to arrive.
    summary = summarize(labels, families=families, auto_pass=dict.fromkeys(families))
    passed = summary["rejected"] == 0
    return {
        "passed": passed,
        "decision": "blind_pass" if passed else "blind_reject",
        "plan_hash": frozen.digest,
        "cases": summary["total"],
        "adjudicated_cases": len(adjudication.votes) if adjudication else 0,
        "rejected_cases": summary["rejected"],
        "rejections": summary["axes"],
    }
