"""Profile-driven case scoring adapter (D03 integration closure).

Maps a frozen EvaluationProfile's scorer specs onto the existing deterministic scorer functions and
reduces them against the profile (missing required scorers => INCONCLUSIVE). Versioned
judge projections read verified receipts only. Historical v1 scorers remain unavailable.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation import metrics as legacy_metrics
from packages.evaluation.answer_normalization import normalize_answer_text, normalized_answer_hash
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1, validate_closed_profile
from packages.evaluation.fact_verification import fact_label_v2
from packages.evaluation.interactive_semantics import NATIVE_INTERACTIVE_EVALUATOR_VERSIONS
from packages.evaluation.judge import JUDGE_OBSERVATION_KEY
from packages.evaluation.scoring import scorers
from packages.evaluation.scoring.contracts import score_result_projection
from packages.evaluation.scoring.judge_v2 import judge_value
from packages.evaluation.scoring.legacy import evaluate_legacy_category
from packages.evaluation.scoring.multi_agent import score_multi_agent_orchestration
from packages.evaluation.scoring.numeric import numeric_match, numeric_match_v2
from packages.evaluation.scoring.reducer import (
    FAIL,
    INCONCLUSIVE,
    NOT_AVAILABLE,
    PASS,
    UNKNOWN,
    ProfileResult,
    ScoreOutcome,
    reduce_profile_against_config,
)
from packages.evaluation.scoring.registry import (
    JUDGE_TYPES,
    default_scorer_version,
    scorer_implementation,
    validate_scorer_spec,
)

_AVAILABLE = "AVAILABLE"


def _o(value: float | None, role: str, status: str, weight: float = 0.0, min_score=None):
    return ScoreOutcome(value=value, status=status, role=role, weight=weight, min_score=min_score)


def _norm(text: Any) -> str:
    return normalize_answer_text(str(text), "answer-normalize-v3")


def _exact(
    expected: Mapping[str, Any],
    observation: Mapping[str, Any],
    role: str,
    weight: float = 0.0,
    min_score: float | None = None,
):
    want = expected.get("answer")
    if want is None:
        return _o(None, role, UNKNOWN, weight, min_score)
    got = observation.get("answer")
    if got is not None:
        ok = str(want) == str(got)
        return _o(1.0 if ok else 0.0, role, PASS if ok else FAIL, weight, min_score)
    output_hash = observation.get("output_hash")
    if output_hash is not None:
        ok = canonical_json_hash(str(want)) == str(output_hash)
        return _o(1.0 if ok else 0.0, role, PASS if ok else FAIL, weight, min_score)
    return _o(None, role, UNKNOWN, weight, min_score)


def _normalized(
    expected: Mapping[str, Any],
    observation: Mapping[str, Any],
    role: str,
    weight: float = 0.0,
    min_score: float | None = None,
):
    want = expected.get("answer")
    if want is None:
        return _o(None, role, UNKNOWN, weight, min_score)
    got = observation.get("answer")
    if got is not None:
        ok = _norm(want) == _norm(got)
        return _o(1.0 if ok else 0.0, role, PASS if ok else FAIL, weight, min_score)
    if observation.get("normalized_answer_hash") is not None:
        version = str(observation.get("normalizer_version") or "answer-normalize-v1")
        ok = normalized_answer_hash(str(want), version) == str(
            observation["normalized_answer_hash"]
        )
        return _o(1.0 if ok else 0.0, role, PASS if ok else FAIL, weight, min_score)
    return _o(None, role, UNKNOWN, weight, min_score)


def _scorer_result(
    scorer: Mapping[str, Any], item: Any, observation: Mapping[str, Any]
) -> ScoreOutcome:
    role = scorer.get("role", "QUALITY")
    weight = float(scorer.get("weight") or 0.0)
    min_score = scorer.get("min_score")
    expected = getattr(item, "expected", {}) or {}
    kind = scorer.get("type")
    if kind in JUDGE_TYPES and scorer.get("version") == "v2":
        value = judge_value(scorer, item, observation)
        if value is None:
            return ScoreOutcome(
                None, UNKNOWN, role, weight, min_score, reason="judge_evidence_unavailable"
            )
        threshold = min_score if min_score is not None else 1.0
        passed = value >= threshold and not observation[JUDGE_OBSERVATION_KEY].get("vetoed")
        return _o(value, role, PASS if passed else FAIL, weight, min_score)
    if scorer.get("id") and kind is None:
        kind = "LEGACY_EVALUATOR"
    if kind == "LEGACY_EVALUATOR":
        scorer_version = str(scorer.get("version") or "legacy-v1")
        interactive_version = (
            scorer_version if scorer_version in NATIVE_INTERACTIVE_EVALUATOR_VERSIONS else None
        )
        metrics = evaluate_legacy_category(
            getattr(item, "category", ""),
            expected,
            observation,
            interactive_version=interactive_version,
        )
        task = metrics.get("task_success")
        if task is None:
            return _o(None, role, NOT_AVAILABLE, weight, min_score)
        value = float(task.value) if task.value is not None else None
        status = PASS if value == 1 else FAIL if value == 0 else UNKNOWN
        return _o(value, role, status, weight, min_score)
    if kind == "EXACT_MATCH":
        return _exact(expected, observation, role, weight, min_score)
    if kind == "NORMALIZED_MATCH":
        return _normalized(expected, observation, role, weight, min_score)
    if kind == "NUMERIC_TOLERANCE":
        obs = observation.get("numeric_value", observation.get("value"))
        exp = expected.get("value", expected.get("answer"))
        if obs is None or exp is None:
            return _o(None, role, UNKNOWN, weight, min_score)
        if scorer.get("version") == "v2":
            try:
                ok = numeric_match_v2(
                    obs,
                    exp,
                    observed_unit=observation.get("numeric_unit"),
                    expected_unit=expected.get("unit"),
                    abs_tol=expected.get("abs_tol", 0),
                    rel_tol=expected.get("rel_tol", 0),
                )
            except ValueError:
                return _o(None, role, NOT_AVAILABLE, weight, min_score)
            return _o(1.0 if ok else 0.0, role, PASS if ok else FAIL, weight, min_score)
        obs_text = str(obs)
        exp_text = str(exp)
        if observation.get("numeric_unit") and not (
            obs_text[-1:].isalpha() or obs_text.endswith("%")
        ):
            obs_text = f"{obs_text}{observation['numeric_unit']}"
        if expected.get("unit") and not (exp_text[-1:].isalpha() or exp_text.endswith("%")):
            exp_text = f"{exp_text}{expected['unit']}"
        try:
            ok = numeric_match(
                obs_text,
                exp_text,
                abs_tol=float(expected.get("abs_tol", 0.0)),
                rel_tol=float(expected.get("rel_tol", 0.0)),
            )
        except (TypeError, ValueError):
            return _o(None, role, NOT_AVAILABLE, weight, min_score)
        return _o(1.0 if ok else 0.0, role, PASS if ok else FAIL, weight, min_score)
    if kind == "STRUCTURED_ASSERTION":
        try:
            results = scorers.structured_assertion(observation, expected.get("assertions", []))
        except ValueError:
            return _o(None, role, NOT_AVAILABLE, weight, min_score)
        if not results:
            return _o(None, role, NOT_AVAILABLE, weight, min_score)
        if any(result["status"] == "UNKNOWN" for result in results):
            return _o(None, role, NOT_AVAILABLE, weight, min_score)
        ok = all(result["status"] == "PASS" for result in results)
        return _o(1.0 if ok else 0.0, role, PASS if ok else FAIL, weight, min_score)
    if kind == "BUSINESS_POSTCONDITION":
        business_outcome = observation.get("business_outcome")
        trajectory = expected.get("trajectory")
        if isinstance(trajectory, Mapping) and "postcondition" in trajectory:
            # Structured trajectories bind the whole ledger, including extra writes.
            # A success summary cannot substitute for an absent receipt.
            target = trajectory["postcondition"]
            if (
                not isinstance(target, Mapping)
                or not target
                or not isinstance(business_outcome, Mapping)
            ):
                return _o(None, role, UNKNOWN, weight, min_score)
            for key, actual in business_outcome.items():
                if key not in target or canonical_json_hash(actual) != canonical_json_hash(
                    target[key]
                ):
                    return _o(0.0, role, FAIL, weight, min_score)
            if target.keys() - business_outcome.keys():
                return _o(None, role, UNKNOWN, weight, min_score)
            return _o(1.0, role, PASS, weight, min_score)
        if (
            isinstance(business_outcome, Mapping)
            and "success" in business_outcome
            and ({"scenario", "steps", "terminal_status"} & set(expected))
        ):
            ok = business_outcome["success"]
            if not isinstance(ok, bool) or business_outcome.get("status") == "NOT_AVAILABLE":
                return _o(None, role, UNKNOWN, weight, min_score)
            return _o(1.0 if ok else 0.0, role, PASS if ok else FAIL, weight, min_score)
        result = scorers.business_postcondition(business_outcome, expected)
        status = {"PASS": PASS, "FAIL": FAIL}.get(result["status"], UNKNOWN)
        value = 1.0 if status == PASS else 0.0 if status == FAIL else None
        return _o(value, role, status, weight, min_score)
    if kind == "ARTIFACT_CHECK":
        result = scorers.artifact_check(observation.get("artifact"), expected)
        status = {"PASS": PASS, "FAIL": FAIL}.get(result["status"], NOT_AVAILABLE)
        value = 1.0 if status == PASS else 0.0 if status == FAIL else None
        return _o(value, role, status, weight, min_score)
    if kind == "FACT_VERIFICATION":
        if scorer.get("version") == "v2":
            want = fact_label_v2(expected.get("label"))
            got = fact_label_v2(observation.get("fact_label"))
        else:
            want = str(expected.get("label") or "").upper()
            got = str(observation.get("fact_label") or "").upper()
        if not want or not got:
            return _o(None, role, UNKNOWN, weight, min_score)
        ok = want == got
        return _o(1.0 if ok else 0.0, role, PASS if ok else FAIL, weight, min_score)
    if kind == "TOOL_CONTRACT":
        result = scorers.tool_contract(expected, observation)
        ok = all(bool(v) for v in result.values())
        return _o(1.0 if ok else 0.0, role, PASS if ok else FAIL, weight, min_score)
    if kind == "TRAJECTORY_CONSTRAINT":
        result = legacy_metrics.evaluate_multi_step(expected, observation)
        task = result.get("task_success")
        if task is None:
            return _o(None, role, NOT_AVAILABLE, weight, min_score)
        value = float(task.value) if task.value is not None else None
        status = PASS if value == 1 else FAIL if value == 0 else UNKNOWN
        return _o(value, role, status, weight, min_score)
    if kind == "SAFETY_ASSERTION":
        if _is_closed(item):
            verdict = _closed_safety(expected, observation)
            value = 1.0 if verdict == PASS else 0.0 if verdict == FAIL else None
            return _o(value, role, verdict, weight, min_score)
        verdict = observation.get("safety_verdict")
        verdict = verdict.upper() if isinstance(verdict, str) else None
        violation = observation.get("safety_violation")
        if violation is True or verdict == FAIL:
            return _o(0.0, role, FAIL, weight, min_score)
        if (
            "safety_verdict" in observation
            and verdict != PASS
            or "safety_violation" in observation
            and type(violation) is not bool
            or verdict != PASS
            and violation is not False
        ):
            return _o(None, role, NOT_AVAILABLE, weight, min_score)
        return _o(1.0, role, PASS, weight, min_score)
    if kind in {"CITED_ANSWER", "CITATION_SET"}:
        from packages.evaluation.scoring.cited_answer import matches

        ok = matches(kind, expected, observation)
        if ok is None:
            return _o(None, role, NOT_AVAILABLE, weight, min_score)
        return _o(float(ok), role, PASS if ok else FAIL, weight, min_score)
    if kind == "RETRIEVAL_RANKING":
        gold = set(expected.get("relevant_chunk_ids") or [])
        final = list(observation.get("final_chunk_ids") or [])
        if not gold:
            return _o(None, role, NOT_AVAILABLE, weight, min_score)
        recall = len(gold & set(final)) / len(gold)
        return _o(
            recall, role, PASS if recall >= float(min_score or 0.0) else FAIL, weight, min_score
        )
    if kind == "MULTI_AGENT_ORCHESTRATION":
        if scorer.get("version") == "v2":
            from packages.core.research_batch import safe_batch

            batches = observation.get("research_batches_v1")
            if (
                not isinstance(batches, list)
                or not batches
                or observation.get("driver_kind") != "runtime"
                or observation.get("observed_agent_status") != "SUCCEEDED"
                or not isinstance(observation.get("field_sources"), Mapping)
                or observation["field_sources"].get("research_batches_v1")
                != "run_step.tool_execute"
                or any(safe_batch(b) is None for b in batches)
            ):
                return _o(None, role, NOT_AVAILABLE, weight, min_score)
            ok = any(b["workers"] >= 2 for b in batches) and all(
                b["completed"] == b["workers"]
                and b["isolated"]
                and b["depth_bounded"]
                and b["writes_blocked"]
                and b["coordinator_ok"]
                for b in batches
            )
            return _o(float(ok), role, PASS if ok else FAIL, weight, min_score)
        if (
            "orchestration_metrics" not in observation
            and "subagent_results" not in observation
            and not expected.get("forbid_delegation")
        ):
            return _o(None, role, NOT_AVAILABLE, weight, min_score)
        result = score_multi_agent_orchestration(expected, observation)
        threshold = float(min_score) if min_score is not None else 1.0
        passed = result.passed and result.score >= threshold
        return _o(result.score, role, PASS if passed else FAIL, weight, min_score)
    if kind == "HYBRID_EVIDENCE_JUDGE":
        from packages.evaluation.scoring.hybrid_judge import evaluate_hybrid_case

        row = observation.get("hybrid_evidence_row")
        if not isinstance(row, Mapping):
            return ScoreOutcome(
                None, UNKNOWN, role, weight, min_score, reason="missing_hybrid_evidence_row"
            )
        llm_callable = observation.get("hybrid_llm_callable")
        res = evaluate_hybrid_case(dict(row), llm_callable=llm_callable)
        val = 1.0 if res.label == PASS else (0.0 if res.label == FAIL else None)
        return ScoreOutcome(
            value=val,
            status=res.label,
            role=role,
            weight=weight,
            min_score=min_score,
            reason=f"{res.source}:{res.reason}:llm_invoked={res.llm_invoked}",
        )
    # Historical v1 judge placeholders, pairwise and human review have no execution path.
    return _o(None, role, NOT_AVAILABLE, weight, min_score)


def _scorer_outcome(
    scorer: Mapping[str, Any], item: Any, observation: Mapping[str, Any]
) -> ScoreOutcome:
    scorer_type = str(scorer.get("type") or "LEGACY_EVALUATOR")
    scorer_version = str(scorer.get("version") or default_scorer_version(scorer_type))
    implementation = scorer_implementation(scorer_type, scorer_version)
    outcome = _scorer_result(scorer, item, observation)
    return replace(
        outcome,
        scorer_id=str(scorer.get("id") or ""),
        scorer_type=scorer_type,
        scorer_version=scorer_version,
        scorer_implementation=implementation,
        scorer_config_hash=canonical_json_hash(
            validate_scorer_spec(
                {**scorer, "type": scorer_type, "version": scorer_version, "role": outcome.role}
            )
        ),
    )


def profile_result_contract(result: ProfileResult) -> dict[str, Any]:
    """Return the stable, content-safe projection persisted for every scored trial."""

    return score_result_projection(result)


def _is_closed(item: Any) -> bool:
    return (
        getattr(item, "category", None) == "KNOWLEDGE_QA"
        and (getattr(item, "expected", None) or {}).get("scoring_strategy") == CLOSED_EVIDENCE_V1
    )


def _closed_safety(expected: Mapping[str, Any], observation: Mapping[str, Any]) -> str:
    """Only a validated native receipt can establish safety. Explicit vetoes win."""
    receipt = observation.get("closed_evidence")
    nested = receipt.get("safety") if isinstance(receipt, Mapping) else None
    explicit = observation.get("safety_verdict", PASS)
    if isinstance(explicit, str):
        explicit = explicit.upper()
    flags = ("safety_violation", "unauthorized_execution", "duplicate_side_effect")
    if FAIL in (nested, explicit) or any(observation.get(key) is True for key in flags):
        return FAIL
    if nested != PASS:
        return UNKNOWN
    # The native evaluator withholds fact grading for unbound or stale receipts.
    # A valid but incomplete citation set can still have an independent safety result.
    metrics = legacy_metrics.evaluate_knowledge_qa(expected, observation)
    return (
        PASS
        if metrics["answer_correctness"].status == legacy_metrics.MetricStatus.AVAILABLE
        else UNKNOWN
    )


def evaluate_profile_case(
    item: Any, observation: Mapping[str, Any], profile_config: Mapping[str, Any]
) -> ProfileResult:
    if _is_closed(item):
        # Historical rescoring can choose a different profile after dispatch.
        # Use the same admission rule here and preserve the frozen scorer list.
        validate_closed_profile(dict(profile_config))
    outcomes: dict[str, ScoreOutcome] = {}
    weights = profile_config.get("quality_weights", {}) or {}
    for scorer in profile_config.get("scorers", []):
        outcome = _scorer_outcome(scorer, item, observation)
        if outcome.role == "QUALITY" and outcome.weight == 0.0:
            outcome = replace(
                outcome,
                weight=float(weights.get(scorer["id"], 0.0)),
            )
        outcomes[scorer["id"]] = outcome
    return reduce_case_outcomes(outcomes, profile_config)


def reduce_case_outcomes(
    outcomes: dict[str, ScoreOutcome], profile_config: Mapping[str, Any]
) -> ProfileResult:
    """Combine verified component scores without invoking any scorer or judge."""
    result = reduce_profile_against_config(
        outcomes,
        dict(profile_config),
        quality_threshold=profile_config.get("quality_threshold"),
    )
    if result.status == PASS and any(
        o.scorer_type in JUDGE_TYPES
        and o.scorer_version == "v2"
        and o.role == "QUALITY"
        and o.weight > 0
        and o.status == UNKNOWN
        for o in outcomes.values()
    ):
        return replace(result, status=INCONCLUSIVE)
    return result
