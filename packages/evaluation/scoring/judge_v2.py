"""One frozen answer-quality judgment per case, with offline verified projections."""

import re
from collections.abc import Mapping
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import check_dispatch
from packages.evaluation.fact_verification import fact_inputs
from packages.evaluation.judge import (
    CLAIM_VERIFICATION_RUBRIC,
    JUDGE_OBSERVATION_KEY,
    JUDGE_VERSION_HASH_LENGTH,
    JUDGE_VERSION_PREFIX,
    REQUIRED_FACTS_RUBRIC,
    AnswerQualityJudge,
    FrozenJudgeProfile,
    JudgeRequest,
    JudgeVerdictStatus,
    judge_profile_from_manifest,
    valid_claim_verdict,
    valid_fact_verdict,
)
from packages.evaluation.required_facts import facts_for_item
from packages.evaluation.scoring.registry import JUDGE_TYPES, validate_scorer_spec

KEY = "profile_judge_v2"
GROUND = "evidence_grounding"


def calibration_prompt_version(scorer: Mapping[str, Any]) -> str:
    """Explicit offline calibration identity including dimension, threshold and judge."""
    return "answer-quality-v2:" + canonical_json_hash(validate_scorer_spec(scorer))


def _invalid():
    return AgentHubError(
        "EVALUATION_PROFILE_JUDGE_MISMATCH",
        "The v2 scorer requires a matching frozen single judge and rubric.",
        409,
    )


def _profile(manifest: Mapping) -> FrozenJudgeProfile:
    profile = judge_profile_from_manifest(manifest)
    if (
        not profile
        or manifest.get("judge_ensemble") is not None
        or profile.algorithm_version != "jv2"
        or canonical_json_hash(manifest["judge_profile"]) != profile.identity_hash
    ):
        raise _invalid()
    return profile


def _marker(profile: FrozenJudgeProfile, types: list[str]) -> dict:
    return {
        "types": types,
        "judge_identity_hash": profile.identity_hash,
        "judge_evaluator_version": profile.evaluator_version,
        "rubric_hash": canonical_json_hash(profile.rubric.projection()),
    }


def _verified_marker(manifest, profile):
    marker = manifest[KEY]
    types = marker["types"]
    if (
        not isinstance(types, list)
        or not types
        or not set(types) <= JUDGE_TYPES
        or marker != _marker(profile, sorted(set(types)))
    ):
        raise _invalid()
    return marker


def bind_profile_judge(manifest: Mapping, config: Mapping, *, verify: bool = False) -> dict:
    """Called before hashing the experiment, then checked on finalize and run creation."""
    from packages.evaluation.scoring.hybrid_runtime import HYBRID_MANIFEST_KEY, has_hybrid_scorer

    result = dict(manifest)
    if has_hybrid_scorer(config):
        hybrid_marker = {"enabled": True, "version": "v1"}
        if verify and result.get(HYBRID_MANIFEST_KEY) != hybrid_marker:
            raise _invalid()
        result[HYBRID_MANIFEST_KEY] = hybrid_marker
    elif HYBRID_MANIFEST_KEY in result:
        raise _invalid()

    scorers = [s for s in config["scorers"] if s["type"] in JUDGE_TYPES and s["version"] == "v2"]
    if not scorers:
        if KEY in result:
            raise _invalid()
        return result
    profile = _profile(result)
    dimensions = {d.name for d in profile.rubric.dimensions}
    for scorer in scorers:
        dimension = GROUND if scorer["type"] == "GROUNDEDNESS" else scorer.get("dimension")
        if scorer["judge_identity_hash"] != profile.identity_hash or (
            dimension is not None and dimension not in dimensions
        ):
            raise _invalid()
    marker = _marker(profile, sorted({s["type"] for s in scorers}))
    if verify and result.get(KEY) != marker:
        raise _invalid()
    return {**result, KEY: marker}


def needs_profile_judge(manifest: Mapping | None) -> bool:
    return isinstance(manifest, Mapping) and KEY in manifest


def _inputs(item):
    if getattr(item, "category", None) == "FACT_VERIFICATION":
        claim, passages = fact_inputs(item.input)
        return claim, None, passages
    # Same ordered question fields and reference as AgentRuntimeEvaluationDriver.
    question = next(
        (
            item.input[k]
            for k in ("query", "question", "request", "action", "task", "scenario")
            if isinstance(item.input.get(k), str)
        ),
        None,
    )
    if not question or not question.strip():
        raise ValueError
    reference = item.expected.get("answer")
    reference = reference if isinstance(reference, str) else None
    evidence = item.expected.get("evidence") or ()
    if not isinstance(evidence, (list, tuple)) or any(
        not isinstance(v, str) or not v.strip() for v in evidence
    ):
        raise ValueError
    return question, reference, tuple(evidence)


def _has_reference(reference, evidence):
    return bool((reference and reference.strip()) or evidence)


def _verdict_fields(verdict):
    # Usage/latency may be attached independently by the billing adapter.
    return {
        k: verdict.get(k)
        for k in (
            "status",
            "score",
            "dimension_scores",
            "rubric_id",
            "rubric_version",
            "judge_identity_hash",
            "judge_evaluator_version",
            "vetoed",
            "veto_triggered",
            "rationale_hash",
        )
    }


def _binding(item, output_hash, verdict, rubric_hash):
    question, reference, evidence = _inputs(item)
    if verdict.get("rubric_id") == CLAIM_VERIFICATION_RUBRIC.rubric_id and (
        rubric_hash != canonical_json_hash(CLAIM_VERIFICATION_RUBRIC.projection())
        or not valid_claim_verdict(verdict, item.expected, output_hash)
        or verdict["claim_result"]["question_hash"] != canonical_json_hash(question)
    ):
        raise ValueError("Invalid claim binding")
    return canonical_json_hash(
        {
            "schema": KEY,
            "item": str(item.id),
            "question": question,
            "reference": reference,
            "evidence": evidence,
            **(
                {"citations": item.expected["citations"]}
                if evidence
                and "citations" in item.expected
                and verdict.get("rubric_id") == CLAIM_VERIFICATION_RUBRIC.rubric_id
                else {}
            ),
            "output_hash": output_hash,
            "rubric_hash": rubric_hash,
            "verdict": _verdict_fields(verdict),
            **(
                {"fact_result_hash": verdict["fact_result_hash"]}
                if "required_facts" in item.expected
                or verdict.get("rubric_id") == CLAIM_VERIFICATION_RUBRIC.rubric_id
                else {}
            ),
        }
    )


def bind_fact_observation(item, answer, verdict, profile):
    """Bind an ordinary driver's fact verdict before any historical profile projection."""
    if not _valid(profile, verdict, item):
        return verdict
    return {
        **verdict,
        "fact_binding": _binding(
            item,
            canonical_json_hash(answer),
            verdict,
            canonical_json_hash(profile.rubric.projection()),
        ),
    }


def _valid_facts(item, verdict):
    facts = facts_for_item(item.expected)
    if facts or verdict.get("rubric_id") == CLAIM_VERIFICATION_RUBRIC.rubric_id:
        return valid_fact_verdict(verdict, facts)
    return verdict.get("rubric_id") != REQUIRED_FACTS_RUBRIC.rubric_id


def _valid(profile, verdict, item):
    if not isinstance(verdict, Mapping) or verdict.get("status") != JudgeVerdictStatus.SCORED:
        return False
    rubric = profile.rubric
    scores = verdict.get("dimension_scores")
    vetoes = verdict.get("veto_triggered", [])
    maximum = rubric.projection()["max_dimension_score"]
    return (
        _valid_facts(item, verdict)
        and verdict.get("judge_identity_hash") == profile.identity_hash
        and verdict.get("judge_evaluator_version") == profile.evaluator_version
        and verdict.get("rubric_id") == rubric.rubric_id
        and type(verdict.get("rubric_version")) is int
        and verdict["rubric_version"] == rubric.rubric_version
        and isinstance(scores, Mapping)
        and set(scores) == {d.name for d in rubric.dimensions}
        and all(type(v) is int and 0 <= v <= maximum for v in scores.values())
        and isinstance(vetoes, list)
        and set(vetoes) <= {v.name for v in rubric.veto_checks}
        and verdict.get("vetoed", False) is bool(vetoes)
        and type(verdict.get("score")) in (int, float)
        and verdict["score"] == (0.0 if vetoes else rubric.normalize(scores))
    )


def observed_non_veto(item, observation, manifest):
    """Binary audit of an explicit frozen veto, without thresholding continuous scores."""
    try:
        profile = _profile(manifest)
        verdict = observation[JUDGE_OBSERVATION_KEY]
        if not profile.rubric.veto_checks or not _valid(profile, verdict, item):
            return None
        if type(verdict.get("vetoed")) is not bool or not isinstance(
            verdict.get("veto_triggered"), list
        ):
            return None
        if KEY in manifest or "required_facts" in item.expected:
            rubric_hash = canonical_json_hash(profile.rubric.projection())
            if KEY in manifest:
                _verified_marker(manifest, profile)
                if observation[KEY]["rubric_hash"] != rubric_hash:
                    return None
                binding = observation[KEY]["binding"]
            else:
                binding = verdict["fact_binding"]
            if binding != _binding(item, observation["output_hash"], verdict, rubric_hash):
                return None
        elif profile.rubric == CLAIM_VERIFICATION_RUBRIC:
            _binding(
                item,
                observation["output_hash"],
                verdict,
                canonical_json_hash(profile.rubric.projection()),
            )
        return not verdict["vetoed"]
    except (AgentHubError, KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        return None


async def score_profile_judge(
    *,
    item,
    observation: Mapping,
    manifest: Mapping | None,
    judge: AnswerQualityJudge | None,
    answer: str | None = None,
) -> dict[str, Any]:
    """Call once before persistence. A prior attempt, even a failed one, is final."""
    result = dict(observation)
    if not needs_profile_judge(manifest) or KEY in result:
        return result
    try:
        profile = _profile(manifest)
        marker = _verified_marker(manifest, profile)
        question, reference, evidence = _inputs(item)
        facts = facts_for_item(item.expected)
        if profile.rubric == CLAIM_VERIFICATION_RUBRIC:
            if not reference or not reference.strip():
                return result
        elif bool(facts) != (profile.rubric == REQUIRED_FACTS_RUBRIC):
            return result
        if "SEMANTIC_JUDGE" not in marker["types"] and not _has_reference(reference, evidence):
            return result
        output_hash = result.get("output_hash")
        if answer is not None:
            if not isinstance(answer, str) or not answer.strip():
                return result
            actual = canonical_json_hash(answer)
            if output_hash is not None and output_hash != actual:
                return result
            output_hash = actual
        if not isinstance(output_hash, str) or not re.fullmatch("[0-9a-f]{64}", output_hash):
            return result
        if facts and JUDGE_OBSERVATION_KEY in result:
            previous = result[JUDGE_OBSERVATION_KEY]
            if previous.get("fact_binding") != _binding(
                item, output_hash, previous, marker["rubric_hash"]
            ):
                return result
        if JUDGE_OBSERVATION_KEY not in result:
            if (
                answer is None
                or not isinstance(judge, AnswerQualityJudge)
                or judge.profile.identity_hash != profile.identity_hash
            ):
                return result
            await check_dispatch()
            result[JUDGE_OBSERVATION_KEY] = await judge.judge(
                JudgeRequest(question, answer, reference, evidence, required_facts=facts)
            )
        verdict = result[JUDGE_OBSERVATION_KEY]
        if _valid(profile, verdict, item):
            result["output_hash"] = output_hash
            result[KEY] = {
                "binding": _binding(item, output_hash, verdict, marker["rubric_hash"]),
                "rubric_hash": marker["rubric_hash"],
            }
    except (AgentHubError, AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        # Missing/malformed evidence cannot grant a score. Never invoke a fallback judge.
        return result
    return result


def judge_value(scorer: Mapping, item, observation: Mapping) -> float | None:
    """Pure projection for materialization, comparisons and historical re-scoring."""
    try:
        verdict = observation[JUDGE_OBSERVATION_KEY]
        digest = scorer["judge_identity_hash"]
        if (
            verdict["status"] != JudgeVerdictStatus.SCORED
            or not _valid_facts(item, verdict)
            or verdict["judge_identity_hash"] != digest
            or verdict["judge_evaluator_version"]
            != JUDGE_VERSION_PREFIX + digest[:JUDGE_VERSION_HASH_LENGTH]
            or observation[KEY]["binding"]
            != _binding(item, observation["output_hash"], verdict, observation[KEY]["rubric_hash"])
        ):
            return None
        dimension = scorer.get("dimension")
        if scorer["type"] == "GROUNDEDNESS":
            _, reference, evidence = _inputs(item)
            if not _has_reference(reference, evidence):
                return None
            dimension = GROUND
        if verdict.get("vetoed"):
            return 0.0
        if dimension:
            value = verdict["dimension_scores"][dimension]
            return value / 4 if type(value) is int and 0 <= value <= 4 else None
        value = verdict["score"]
        return float(value) if type(value) in (float, int) and 0 <= value <= 1 else None
    except (KeyError, AttributeError, TypeError, ValueError, ArithmeticError):
        return None


async def historical_judge_observation(item, observation, manifest, config):
    """Reuse a trusted historical driver's open-ended verdict without dispatch."""
    if not any(s["type"] in JUDGE_TYPES and s["version"] == "v2" for s in config["scorers"]):
        return observation
    try:
        bound = bind_profile_judge(manifest, config)
        if KEY in observation:
            _verified_marker(manifest, _profile(bound))
            if (
                observation[KEY]["rubric_hash"] != bound[KEY]["rubric_hash"]
                or observation[KEY]["binding"]
                != _binding(
                    item,
                    observation["output_hash"],
                    observation[JUDGE_OBSERVATION_KEY],
                    bound[KEY]["rubric_hash"],
                )
                or not _valid(_profile(bound), observation[JUDGE_OBSERVATION_KEY], item)
            ):
                raise _invalid()
            return observation
        if KEY not in manifest and item.expected.get("open_ended") is True:
            return await score_profile_judge(
                item=item, observation=observation, manifest=bound, judge=None, answer=None
            )
    except (AgentHubError, KeyError, TypeError, ValueError, AttributeError):
        pass
    return {k: v for k, v in observation.items() if k != KEY}
