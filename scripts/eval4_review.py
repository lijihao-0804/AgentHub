"""Opt-in, non-replay Experiment A review. No default gateway or file output."""

from collections.abc import Mapping

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.adjudication import ARBITER, preflight_review, review
from packages.evaluation.claim_audit import build_prompt, decide


async def review_one(
    gateway,
    task: Mapping,
    *,
    required: frozenset[str],
    request_id: str,
) -> dict:
    """Review one authorized synthetic answer with an injected EvaluationGateway.

    The caller binds required from the trusted collection contract and supplies
    a stable ID unique to this evaluation attempt. Only named evidence travels
    to judges. Dispatch failures stop the caller without retry or a fake ballot.
    """
    if type(request_id) is not str or not request_id.strip():
        raise ValueError("Invalid review request ID")
    # Snapshot once before any await. Do not include expected labels, case IDs,
    # unbound evidence, other ballots or arbitrary caller metadata in prompts.
    evidence = task.get("evidence")
    frozen = {key: task.get(key) for key in ("prompt", "obligation", "answer")}
    frozen["evidence"] = (
        {k: v for k, v in evidence.items() if k in required}
        if isinstance(evidence, Mapping) and type(required) is frozenset
        else {}
    )
    votes = {}

    def result(verdict, reason):
        return {
            "verdict": verdict,
            "reason": reason,
            "calls": len(votes),
            "ballots": votes,
        }

    terminal = preflight_review(frozen, required)
    if terminal is not None:
        return result(*terminal)
    # Validate even the second and conditional prompts before paying for the first.
    try:
        direct = build_prompt(frozen, atomic=False)
        atomic = build_prompt(frozen, atomic=True)
        arbiter = (ARBITER, direct[1])
        if any(
            len(system.encode()) + len(user.encode()) > 6000
            for system, user in (direct, atomic, arbiter)
        ):
            return result("UNKNOWN", "PROMPT_TOO_LARGE")
    except (ValueError, TypeError):
        return result("UNKNOWN", "INVALID_ASSESSMENT")

    async def ballot(arm, prompt):
        # Do not bind identity to mutable content. Reusing an ID must never
        # create another paid attempt just because the answer changed.
        key = canonical_json_hash(["eval4-review-v1", request_id, arm])
        try:
            response = await gateway.ask(key, *prompt, max_tokens=128 if arm == "arbiter" else 512)
        except Exception:
            raise RuntimeError("Review dispatch failed") from None
        text = response.get("text") if isinstance(response, Mapping) else None
        decision = decide(frozen, text, atomic=arm == "atomic")
        votes[arm] = {"verdict": decision["verdict"], "invalid": decision["invalid"]}
        return decision["verdict"]

    first = await ballot("direct", direct)
    second = await ballot("atomic", atomic)
    if any(v["invalid"] for v in votes.values()):
        return result("UNKNOWN", "INVALID_BALLOT")
    verdict, reason = review(frozen, required, first, second)
    if reason == "REVIEW_NEEDED":
        third = await ballot("arbiter", arbiter)
        if votes["arbiter"]["invalid"]:
            return result("UNKNOWN", "INVALID_BALLOT")
        verdict, reason = review(frozen, required, first, second, arbiter=third)
    return result(verdict, reason)
