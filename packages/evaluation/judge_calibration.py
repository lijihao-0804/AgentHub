"""Judge bias calibration utilities: length bias & position bias checks (E2)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from statistics import mean
from typing import Any

from packages.evaluation.judge import AnswerQualityJudge, JudgeRequest, JudgeVerdictStatus


@dataclass(frozen=True, slots=True)
class LengthBiasPair:
    """Two answers with identical facts/conclusions but different verbosity."""

    pair_id: str
    question: str
    concise_answer: str
    verbose_answer: str
    reference_answer: str | None = None
    evidence: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PositionBiasPair:
    """Two candidate answers compared in both (A, B) and (B, A) order."""

    pair_id: str
    question: str
    answer_a: str
    answer_b: str


async def evaluate_length_bias(
    judge: AnswerQualityJudge,
    pairs: Sequence[LengthBiasPair],
    *,
    delta_threshold: float = 0.08,
) -> dict[str, Any]:
    """Measure whether equivalent-content verbose answers receive systematically higher scores."""

    deltas: list[float] = []
    details: list[dict[str, Any]] = []
    for pair in pairs:
        concise_v = await judge.judge(
            JudgeRequest(
                question=pair.question,
                answer=pair.concise_answer,
                reference_answer=pair.reference_answer,
                evidence=pair.evidence,
            )
        )
        verbose_v = await judge.judge(
            JudgeRequest(
                question=pair.question,
                answer=pair.verbose_answer,
                reference_answer=pair.reference_answer,
                evidence=pair.evidence,
            )
        )
        c_score = (
            concise_v.get("score") if concise_v.get("status") == JudgeVerdictStatus.SCORED else None
        )
        v_score = (
            verbose_v.get("score") if verbose_v.get("status") == JudgeVerdictStatus.SCORED else None
        )
        delta = (v_score - c_score) if (c_score is not None and v_score is not None) else None
        if delta is not None:
            deltas.append(delta)
        details.append(
            {
                "pair_id": pair.pair_id,
                "concise_score": c_score,
                "verbose_score": v_score,
                "verbose_minus_concise": delta,
            }
        )
    mean_delta = mean(deltas) if deltas else None
    return {
        "pair_count": len(pairs),
        "scored_pair_count": len(deltas),
        "mean_verbose_minus_concise": mean_delta,
        "length_bias_detected": (
            abs(mean_delta) >= delta_threshold if mean_delta is not None else False
        ),
        "delta_threshold": delta_threshold,
        "pairs": details,
    }


async def evaluate_position_bias(
    compare_fn: Callable[[str, str, str], Awaitable[str]],
    pairs: Sequence[PositionBiasPair],
    *,
    inconsistency_threshold: float = 0.2,
) -> dict[str, Any]:
    """Swap (A, B) -> (B, A) and measure position consistency.

    ``compare_fn(question, first_answer, second_answer)`` must return
    ``"FIRST"``, ``"SECOND"``, or ``"TIE"``.
    """

    consistent = 0
    first_slot_wins = 0
    second_slot_wins = 0
    details: list[dict[str, Any]] = []
    for pair in pairs:
        forward = (await compare_fn(pair.question, pair.answer_a, pair.answer_b)).upper()
        swapped = (await compare_fn(pair.question, pair.answer_b, pair.answer_a)).upper()

        for verdict in (forward, swapped):
            if verdict == "FIRST":
                first_slot_wins += 1
            elif verdict == "SECOND":
                second_slot_wins += 1

        mapped_forward = {"FIRST": "A", "SECOND": "B", "TIE": "TIE"}.get(forward, "INVALID")
        mapped_swapped = {"FIRST": "B", "SECOND": "A", "TIE": "TIE"}.get(swapped, "INVALID")
        is_consistent = mapped_forward == mapped_swapped and mapped_forward != "INVALID"
        if is_consistent:
            consistent += 1
        details.append(
            {
                "pair_id": pair.pair_id,
                "forward_winner": mapped_forward,
                "swapped_winner": mapped_swapped,
                "consistent": is_consistent,
            }
        )
    total = len(pairs)
    consistency_rate = consistent / total if total else None
    inconsistency_rate = (1.0 - consistency_rate) if consistency_rate is not None else None
    return {
        "pair_count": total,
        "consistent_count": consistent,
        "consistency_rate": consistency_rate,
        "inconsistency_rate": inconsistency_rate,
        "first_slot_wins": first_slot_wins,
        "second_slot_wins": second_slot_wins,
        "position_bias_detected": (
            inconsistency_rate >= inconsistency_threshold
            if inconsistency_rate is not None
            else False
        ),
        "pairs": details,
    }


__all__ = [
    "LengthBiasPair",
    "PositionBiasPair",
    "evaluate_length_bias",
    "evaluate_position_bias",
]
