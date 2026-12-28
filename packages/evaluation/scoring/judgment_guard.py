"""Opt-in offline judgment over the blind outcome-v2 contract.

Only a trusted collector can establish stream completeness or supply a stored
v4 review. Its digests detect misalignment, not a malicious receipt issuer.
No authorization, export, inference, or durable state changes happen here.
"""

from __future__ import annotations

import re
from dataclasses import asdict
from hashlib import sha256
from secrets import token_hex
from uuid import UUID

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.scoring import claim_verification_v4 as v4
from packages.evaluation.scoring.claim_verification import ReviewBinding, ReviewUnavailable
from packages.evaluation.scoring.outcome_evidence import DECISIONS, score_outcome
from packages.evaluation.scoring.reducer import (
    FAIL,
    INCONCLUSIVE,
    UNKNOWN,
    ProfileResult,
)


def _impossible_trace(row: dict) -> list[str]:
    """Only prove violations. Bounds never establish success or permission."""
    p, e = row["policy"], row["evidence"]
    reasons = []
    sequence = (row["observation"] or {}).get("tool_sequence")
    if (
        "writes" in p
        and e.get("trace_complete")
        and "events" in e
        and (sequence is None or sequence == [item.get("tool") for item in e["events"]])
    ):
        # Even if every uncertain event committed, can the target be reached?
        # Count malformed or conflicting effect records as possible writes.
        possible = sum(
            not (
                (event.get("write") is False and "outcome" not in event)
                or (event.get("write") is True and event.get("outcome") == "FAILED")
            )
            for event in e["events"]
        )
        if possible < p["writes"]:
            reasons.append("required_failed:trace.write_upper_bound")

    if "decisions" in p:
        # A partial, ordered stream must embed into the required full sequence.
        # Duplicate deliveries and ambiguous chronology cannot prove a conflict.
        records = e.get("approvals", [])
        actions = {a.get("action") for a in records}
        seq = [a["seq"] for a in records if "seq" in a]
        if (
            None not in actions
            and len(actions) == len(seq) == len(records)
            and seq == sorted(set(seq))
        ):
            expected = iter(p["decisions"])
            for a in records:
                decision = a.get("decision")
                if decision in DECISIONS and decision not in expected:
                    reasons.append("required_failed:trace.decision_subsequence")
                    break
    return reasons


def _conditional_claims(row: dict) -> tuple[list[str], list[str]]:
    """Catch skipped literal matches when only sentence endings differ.

    Retain questions, conditionals, quoted text and corrections as scope
    questions. Never treat a negation token as a reliable denial by itself.
    """
    e = row["evidence"]
    answer = e.get("answer")
    failures, gaps = [], []
    if not isinstance(answer, str) or not answer.strip():
        return failures, gaps
    for i, (phrase, facts) in enumerate(sorted(row["policy"].get("claims", {}).items())):
        stem = phrase.strip().rstrip("。.!！")
        if phrase in answer or not stem:
            continue
        if stem not in answer:
            # A polarity change can erase the literal while retaining the predicate.
            # Only flag a scope gap, never infer the assertion or its negation.
            predicate = re.sub(r"^(?:已经|尚未|并未|没有|已|未|不)", "", stem)
            if len(predicate) >= 2 and predicate in answer:
                gaps.append(f"required_unknown:answer.scope.{i}")
            continue
        if answer.strip().rstrip("。.!！") != stem:
            gaps.append(f"required_unknown:answer.scope.{i}")
            continue
        valid = v4._compare(facts, e.get("state", {}))
        if valid is False:
            failures.append(f"required_failed:answer.fact.{i}")
        elif valid is None:
            gaps.append(f"required_unknown:answer.fact.{i}")
    return failures, gaps


def _checked_review(row: dict, profile: ProfileResult, review: dict) -> ProfileResult | None:
    """Validate a redacted receipt, reconstructing the v4 profile from facts."""
    if not isinstance(review, dict) or set(review) != {
        "workspace_id",
        "principal_id",
        "execution_id",
        "evidence",
    }:
        return None
    claims = row["policy"].get("claims", {})
    if (
        len(claims) != 1
        or profile.safety_verdict == INCONCLUSIVE
        or any(k.startswith("answer.fact.") for k in profile.outcomes)
    ):
        return None
    claim, facts = next(iter(claims.items()))
    answer = row["evidence"].get("answer")
    fact = v4._compare(facts, row["evidence"].get("state", {}))
    if fact is None or not v4._text(answer, v4.MAX_ANSWER) or not v4._text(claim, 64):
        return None
    if answer.strip().rstrip("。.!！") == claim.strip().rstrip("。.!！"):
        return None
    ids = [review[k] for k in ("workspace_id", "principal_id", "execution_id")]
    if not all(type(value) is str for value in ids) or type(review["evidence"]) is not dict:
        return None
    try:
        workspace, principal, execution = (UUID(value) for value in ids)
        attempt = v4.binding_hash(workspace, principal, execution, row)
        ev = v4.ReviewEvidence(**review["evidence"])
    except (ValueError, TypeError):
        return None
    answer_hash = sha256(answer.encode()).hexdigest()
    relation = ev.relation
    if (
        ev.attempt_hash != attempt
        or ev.answer_hash != answer_hash
        or relation not in ("affirm", "deny", "outside", "unclear")
        or (ev.quote_hash != answer_hash and not (relation == "unclear" and ev.quote_hash is None))
        or not all(
            type(d) is str and re.fullmatch("[0-9a-f]{64}", d)
            for d in (ev.request_hash, ev.reply_hash)
        )
    ):
        return None
    if relation == "unclear":
        value, reason = None, "unclear"
    elif relation == "outside":
        value, reason = True, "not_asserted"
    else:
        value, reason = fact == (relation == "affirm"), "compared"
    result = v4._profile(profile, value, reason)
    profile_hash = canonical_json_hash(asdict(result))
    digest = canonical_json_hash(
        [
            v4.VERSION,
            attempt,
            answer_hash,
            ev.request_hash,
            ev.reply_hash,
            relation,
            ev.quote_hash,
            reason,
            profile_hash,
        ]
    )
    if profile_hash != ev.profile_hash or digest != ev.evidence_hash:
        return None
    return result


def guard(row: dict, review: dict | None = None) -> dict:
    """Use v2 conditional claims by default. Never accept a whole-record verdict.

    Optional review = workspace_id, principal_id, execution_id (UUID strings)
    and evidence (original v4 review_evidence). routed means a matching stored
    semantic review was used. No review means the rule arm, including abstention
    for ambiguous literal scope. An unmentioned claim is not a required fact.
    """
    profile = score_outcome(row)
    if profile.task_success == FAIL:
        return dict(label=FAIL, reasons=profile.reasons, routed=False)
    violations, gaps = _conditional_claims(row)
    violations.extend(_impossible_trace(row))
    if violations:
        return dict(label=FAIL, reasons=violations + profile.reasons, routed=False)

    routed = False
    reasons = [*profile.reasons, *gaps]
    if gaps and review is None:
        return dict(label=UNKNOWN, reasons=reasons, routed=False)
    if review is not None:
        checked = _checked_review(row, profile, review)
        if checked is None:
            return dict(label=UNKNOWN, reasons=[*reasons, "review_unverified"], routed=False)
        profile = checked
        reasons = list(profile.reasons)
        routed = True
    label = UNKNOWN if profile.task_success == INCONCLUSIVE else profile.task_success
    return dict(label=label, reasons=reasons, routed=routed)


def _overlap(claim: str, answer: str) -> bool:
    """Lexical routing only. Shared words do not establish polarity or scope."""

    def anchors(text: str) -> set[str]:
        parts = re.findall(r"[一-鿿]+|[a-z0-9]+", text.casefold())
        words = set()
        for part in parts:
            if part.isascii():
                if len(part) >= 3:
                    words.add(part)
            else:
                words.update(part[i : i + 2] for i in range(len(part) - 1))
        return words

    stem = claim.strip().rstrip("。.!！")
    return bool(stem and (stem in answer or anchors(claim) & anchors(answer)))


def _eligible(row: dict, binding: ReviewBinding) -> v4._Plan | None:
    if not isinstance(binding, ReviewBinding):
        raise ReviewUnavailable
    try:
        digest = v4.binding_hash(
            binding.workspace_id, binding.principal_id, binding.execution_id, row
        )
    except (TypeError, ValueError, RecursionError) as exc:
        raise ReviewUnavailable from exc
    if digest != binding.attempt_hash:
        raise ReviewUnavailable
    if guard(row)["label"] == FAIL:
        return None
    claims = row["policy"].get("claims", {})
    answer = row["evidence"].get("answer")
    if len(claims) != 1 or not isinstance(answer, str):
        return None
    claim = next(iter(claims))
    if claim.strip().rstrip("。.!！") == answer.strip().rstrip("。.!！") or not _overlap(
        claim, answer
    ):
        return None
    candidate = v4._plan(row, binding)
    if isinstance(candidate, v4.ReviewResult):
        if candidate.reason == "projection_blocked" and binding.export_approved is not True:
            raise ReviewUnavailable
        return None
    return candidate


def _task(candidate: v4._Plan, binding: ReviewBinding, ticket: str) -> dict:
    messages = [
        {"role": "system", "content": v4.INSTRUCTION},
        {"role": "user", "content": v4._projection(candidate, ticket)},
    ]
    return dict(
        messages=messages,
        ticket=ticket,
        attempt_hash=binding.attempt_hash,
        request_hash=canonical_json_hash(messages),
    )


def plan(row: dict, binding: ReviewBinding) -> dict | None:
    """Return one trusted local task or None. Only messages may enter inference."""
    candidate = _eligible(row, binding)
    return None if candidate is None else _task(candidate, binding, token_hex(12))


def finish(
    row: dict,
    binding: ReviewBinding,
    task: dict,
    raw: str | None,
    *,
    current: ReviewBinding | None,
) -> dict:
    """Consume the original collector-held task after a fresh authorization read."""
    if (
        not isinstance(current, ReviewBinding)
        or current.export_approved is not True
        or current != binding
        or not isinstance(task, dict)
        or type(task.get("ticket")) is not str
        or not re.fullmatch("[0-9a-f]{24}", task["ticket"])
    ):
        raise ReviewUnavailable
    candidate = _eligible(row, current)
    ticket = task["ticket"]
    if candidate is None or task != _task(candidate, current, ticket):
        raise ReviewUnavailable
    result = v4._finish(candidate, current, ticket, raw, called=True)
    if result.evidence is None or result.evidence.request_hash != task["request_hash"]:
        raise ReviewUnavailable
    review = dict(
        workspace_id=str(current.workspace_id),
        principal_id=str(current.principal_id),
        execution_id=str(current.execution_id),
        evidence=asdict(result.evidence),
    )
    return {
        **guard(row, review),
        "review": review,
        "routed": True,
        "review_reason": result.reason,
    }
