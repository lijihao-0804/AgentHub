"""Strict, deterministic validation for M7 evaluation dataset items."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from graphlib import CycleError, TopologicalSorter
from typing import Any, NoReturn

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1, parse_closed_gold
from packages.evaluation.datasets.families import (
    normalized_identity,
    validate_family_splits,
    validate_observed_copies,
)
from packages.evaluation.datasets.scenario_contracts import ScenarioExpected, ScenarioInput
from packages.evaluation.fact_verification import fact_inputs
from packages.evaluation.interactive_semantics import (
    INTERACTIVE_CONTRACT_SCHEMA_VERSION,
    interactive_v3_slot,
)
from packages.evaluation.models import EvaluationDatasetCategory, EvaluationDatasetSplit
from packages.tools.validation import is_valid_tool_identity

_SECRET_KEYS = frozenset(
    {
        "access_token",
        "api_key",
        "authorization",
        "checkpoint",
        "credential",
        "customer_record",
        "encrypted_secret",
        "password",
        "raw_prompt",
        "secret",
        "system_prompt",
        "token",
        "tool_arguments",
        "tool_results",
    }
)

# The category schemas intentionally stay small in M7-A.  Later importers normalize legacy
# benchmark formats into these explicit shapes; accepting arbitrary dictionaries here would make
# dataset hashes and evaluator semantics ambiguous.
#
# ``open_ended`` is the one optional flag the free-text categories share: it is how a
# case opts into the supplementary LLM-as-judge score.  Without it in these shapes the
# flag is unexpressible, the driver's ``open_ended is True`` test never passes, and a
# judge an experiment was frozen with would be rebuilt by the worker only to score
# nothing.  The deterministic evaluators stay primary for these cases either way.
_OPEN_ENDED = frozenset({"open_ended", "required_facts"})
_PRECEDENCE = frozenset({"precedence", "precedence_per_object"})
_CATEGORY_SHAPES: dict[str, tuple[frozenset[str], frozenset[str], frozenset[str]]] = {
    "RETRIEVAL": (frozenset({"query"}), frozenset({"relevant_chunk_ids"}), frozenset()),
    "KNOWLEDGE_QA": (
        frozenset({"question"}),
        frozenset({"answer", "citations"}),
        _OPEN_ENDED
        | frozenset(
            {
                "success_conditions",
                "normalized_match",
                "scoring_strategy",
                "evidence",
                "evidence_sets",
            }
        ),
    ),
    "TOOL": (
        frozenset({"request"}),
        frozenset({"tool_identity", "arguments"}),
        frozenset({"tool_sequence", "execution_contract"}) | _PRECEDENCE,
    ),
    "NO_ANSWER": (frozenset({"question"}), frozenset({"answer"}), _OPEN_ENDED),
    "FACT_VERIFICATION": (
        frozenset({"claim"}),
        frozenset({"label"}),
        frozenset(),
    ),
    "APPROVAL": (
        frozenset({"action"}),
        frozenset({"decision"}),
        _PRECEDENCE,
    ),
    "MULTI_STEP": (
        frozenset({"task"}),
        frozenset({"steps"}),
        frozenset({"terminal_status", "scenario", "trajectory", "execution_contract"})
        | _PRECEDENCE,
    ),
    "FAILURE": (
        frozenset({"scenario"}),
        frozenset({"status", "failure_code"}),
        frozenset(),
    ),
    "INTERACTIVE": (
        frozenset({"task", "environment_ref", "simulator"}),
        frozenset({"assertions"}),
        frozenset(
            {
                "canary",
                "approval_decisions",
                "required_tools",
                "forbidden_tools",
                "interactive_contract",
                "execution_contract",
                "scenario_id",
                "answer",
            }
        )
        | _PRECEDENCE,
    ),
    "PREFIX_REGRESSION": (
        frozenset({"prefix_messages"}),
        frozenset({"acceptable_actions"}),
        frozenset({"forbidden_actions", "required_evidence", "decision_category"}),
    ),
}


_OBSERVED_SOURCE_KINDS = frozenset(
    {"agent_run", "run", "observed_run", "feedback", "run_feedback", "user_feedback"}
)
_OBSERVED_SOURCE_FIELDS = frozenset(
    {
        "feedback_id",
        "source_run_id",
        "agent_run_id",
        "run_id",
        "observed_status",
        "observed_failure_code",
    }
)


def require_dev_split(split: str) -> None:
    if split != "DEV":
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID", "Observed runs and feedback require DEV.", 422
        )


def validate_observed_sources(items: Sequence[Mapping[str, Any]]) -> None:
    """Recheck observation requirements on import and publication of old drafts.

    Keep driver eligibility out of normalization so historical dataset hashes
    and the original scoring of already published runs remain reproducible.
    """
    observed = []
    for item in items:
        if "execution_contract" in item["expected"]:
            from packages.evaluation.execution_outcomes import supports_execution_contract

            if not supports_execution_contract(item["category"], item["input"]):
                raise AgentHubError(
                    "EVALUATION_DATASET_INVALID",
                    "Scripted MULTI_STEP scenarios do not support execution_contract.",
                    422,
                )
        source = item["source_provenance"]
        kind = normalized_identity(source["source_kind"]).replace("-", "_").replace(" ", "_")
        if (
            kind in _OBSERVED_SOURCE_KINDS
            or not _OBSERVED_SOURCE_FIELDS.isdisjoint(source)
            or "source_run_id" in item["input"]
        ):
            require_dev_split(item["split"])
            observed.append(item)
    if observed:
        validate_observed_copies(items, observed)


def validate_dataset_item(raw: Mapping[str, Any]) -> dict[str, Any]:
    item = _normalize_item(raw)
    validate_observed_sources([item])
    return item


def _normalize_item(raw: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise AgentHubError("EVALUATION_DATASET_INVALID", "Dataset item must be an object.", 422)
    expected_keys = {
        "case_key",
        "split",
        "category",
        "input",
        "expected",
        "tags",
        "source_provenance",
        "ordinal",
    }
    if set(raw) != expected_keys:
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            "Dataset item fields do not match the M7 schema.",
            422,
        )

    case_key = raw["case_key"]
    if not isinstance(case_key, str) or not case_key.strip() or len(case_key) > 200:
        raise AgentHubError("EVALUATION_DATASET_INVALID", "case_key is invalid.", 422)
    split = _enum_value(raw["split"], EvaluationDatasetSplit, "split")
    category = _enum_value(raw["category"], EvaluationDatasetCategory, "category")
    input_value = _object(raw["input"], "input")
    expected_value = _object(raw["expected"], "expected")
    tags = raw["tags"]
    if (
        not isinstance(tags, Sequence)
        or isinstance(tags, (str, bytes))
        or any(not isinstance(tag, str) or not tag.strip() for tag in tags)
    ):
        raise AgentHubError("EVALUATION_DATASET_INVALID", "tags must be a list of strings.", 422)
    source = _object(raw["source_provenance"], "source_provenance")
    if not isinstance(source.get("source_kind"), str) or not isinstance(
        source.get("source_id"), str
    ):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            "source_provenance requires source_kind and source_id.",
            422,
        )
    ordinal = raw["ordinal"]
    if isinstance(ordinal, bool) or not isinstance(ordinal, int) or ordinal < 0:
        raise AgentHubError("EVALUATION_DATASET_INVALID", "ordinal must be non-negative.", 422)
    _reject_secret_keys({"input": input_value, "expected": expected_value, "source": source})

    required_input, required_expected, optional_expected = _CATEGORY_SHAPES[category]
    optional_input = (
        {"scenario"}
        if category == "MULTI_STEP"
        else {"seed", "max_turns", "max_tokens", "max_cost_cny", "seed_open_ticket"}
        if category == "INTERACTIVE"
        else {
            "prefix_observations",
            "memory_context",
            "state_snapshot",
            "cutoff_step_index",
            "source_run_id",
            "available_actions",
        }
        if category == "PREFIX_REGRESSION"
        else set()
    )
    if category == "RETRIEVAL":
        optional_input = set(optional_input) | {"knowledge_base_id"}
        optional_expected = set(optional_expected) | {"evidence_sets", "relevant_chunk_ids_by_kb"}
    if category == "FACT_VERIFICATION":
        optional_input = set(optional_input) | {"evidence"}
    if (
        not required_input.issubset(input_value)
        or not set(input_value).issubset(required_input | optional_input)
        or not required_expected.issubset(expected_value)
        or not set(expected_value).issubset(required_expected | optional_expected)
    ):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            f"{category} input/expected fields do not match the category schema.",
            422,
        )
    if "execution_contract" in expected_value:
        from packages.evaluation.execution_outcomes import validate_contract

        try:
            validate_contract(expected_value["execution_contract"], category=category)
        except ValueError:
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "Expected execution_contract is invalid.", 422
            ) from None
    if category == "MULTI_STEP" and ("scenario" in input_value or "scenario" in expected_value):
        try:
            scenario = ScenarioInput.model_validate(input_value.get("scenario"))
            ScenarioExpected.model_validate(expected_value.get("scenario"))
            if input_value["task"] != scenario.user_turns[0]:
                raise ValueError("SCENARIO_TASK_MUST_MATCH_FIRST_TURN")
        except ValueError as error:
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "Scenario input/expected is invalid.", 422
            ) from error
    if "open_ended" in expected_value and not isinstance(expected_value["open_ended"], bool):
        raise AgentHubError("EVALUATION_DATASET_INVALID", "open_ended must be a boolean.", 422)
    from packages.evaluation.contamination import validate_exclusions, validate_semantic_reference
    from packages.evaluation.required_facts import facts_for_item

    validate_exclusions(source)
    validate_semantic_reference(source, expected_value)
    try:
        facts_for_item(expected_value)
    except ValueError as error:
        raise AgentHubError("EVALUATION_DATASET_INVALID", str(error), 422) from None
    _validate_category_types(category, input_value, expected_value)
    if category in {"TOOL", "APPROVAL", "MULTI_STEP", "INTERACTIVE"}:
        _validate_precedence(expected_value)
    if category == "KNOWLEDGE_QA" and "evidence" in expected_value:
        _validate_claim_evidence(expected_value, source)
    return {
        "case_key": case_key.strip(),
        "split": split,
        "category": category,
        "input": dict(input_value),
        "expected": dict(expected_value),
        "tags": list(tags),
        "source_provenance": dict(source),
        "ordinal": ordinal,
    }


def validate_dataset_items(items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    normalized = _normalize_items(items)
    validate_observed_sources(normalized)
    return normalized


def _normalize_items(items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)) or not items:
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID", "A dataset version requires at least one item.", 422
        )
    normalized = [_normalize_item(item) for item in items]
    case_keys = [item["case_key"] for item in normalized]
    if len(case_keys) != len(set(case_keys)):
        raise AgentHubError(
            "EVALUATION_DATASET_DUPLICATE_CASE_KEY",
            "case_key must be unique within a dataset version.",
            422,
        )
    ordinals = [item["ordinal"] for item in normalized]
    if len(ordinals) != len(set(ordinals)):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID", "ordinal must be unique within a dataset version.", 422
        )

    input_hashes: set[str] = set()
    provenance_hashes: set[str] = set()
    for item in normalized:
        input_identity = canonical_json_hash({"category": item["category"], "input": item["input"]})
        if input_identity in input_hashes:
            raise AgentHubError(
                "EVALUATION_DATASET_DUPLICATE_INPUT",
                "Dataset items must not repeat a normalized input across splits.",
                422,
            )
        input_hashes.add(input_identity)
        provenance_identity = canonical_json_hash(item["source_provenance"])
        if provenance_identity in provenance_hashes:
            raise AgentHubError(
                "EVALUATION_DATASET_DUPLICATE_PROVENANCE",
                "Dataset source provenance must identify each source case once.",
                422,
            )
        provenance_hashes.add(provenance_identity)
    validate_family_splits(normalized)
    return sorted(normalized, key=lambda item: (item["ordinal"], item["case_key"]))


def dataset_content_hash(items: Sequence[Mapping[str, Any]], *, schema_version: int = 1) -> str:
    # Historical identities are independent of the current write policy.
    normalized = _normalize_items(items)
    return canonical_json_hash({"schema_version": schema_version, "items": normalized})


def validate_variant_metadata(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise AgentHubError(
            "EVALUATION_VARIANT_METADATA_INVALID",
            "Variant metadata must be an object.",
            422,
        )
    _reject_secret_keys(value)
    normalized = dict(value)
    try:
        canonical_json_hash(normalized)
    except (TypeError, ValueError):
        raise AgentHubError(
            "EVALUATION_VARIANT_METADATA_INVALID",
            "Variant metadata must be JSON-compatible.",
            422,
        ) from None
    return normalized


def _object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise AgentHubError("EVALUATION_DATASET_INVALID", f"{field} must be an object.", 422)
    return dict(value)


def _enum_value(value: Any, enum_type: type, field: str) -> str:
    try:
        return enum_type(value).value
    except (TypeError, ValueError):
        raise AgentHubError("EVALUATION_DATASET_INVALID", f"{field} is invalid.", 422) from None


def _reject_secret_keys(value: Any) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if str(key).lower() in _SECRET_KEYS:
                raise AgentHubError(
                    "EVALUATION_DATASET_SECRET_FORBIDDEN",
                    "Dataset content must not contain credentials or tokens.",
                    422,
                )
            _reject_secret_keys(item)
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for item in value:
            _reject_secret_keys(item)


def _validate_category_types(
    category: str, input_value: Mapping[str, Any], expected_value: Mapping[str, Any]
) -> None:
    if category == "FACT_VERIFICATION":
        try:
            fact_inputs(input_value)
        except ValueError:
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "Expected a claim and optional text passages.", 422
            ) from None
        # The frozen scorer owns label semantics, including legacy datasets
        # with non-text labels. Only the model-facing input is projected here.
    if category in {"RETRIEVAL", "KNOWLEDGE_QA", "NO_ANSWER"} and not isinstance(
        input_value.get("query", input_value.get("question")), str
    ):
        raise AgentHubError("EVALUATION_DATASET_INVALID", "The query/question must be text.", 422)
    if category == "RETRIEVAL" and not _string_list(expected_value["relevant_chunk_ids"]):
        raise AgentHubError("EVALUATION_DATASET_INVALID", "Retrieval ground truth is invalid.", 422)
    if category == "RETRIEVAL":
        _validate_retrieval_groups(expected_value, input_value.get("knowledge_base_id"))
    if (
        category == "RETRIEVAL"
        and "knowledge_base_id" in input_value
        and not isinstance(input_value["knowledge_base_id"], str)
    ):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID", "Retrieval knowledge_base_id is invalid.", 422
        )
    if category == "KNOWLEDGE_QA":
        _validate_knowledge_qa_scoring(expected_value)
    if category == "KNOWLEDGE_QA":
        if not isinstance(expected_value["answer"], str) or not _string_list(
            expected_value["citations"]
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                "Knowledge QA expected data is invalid.",
                422,
            )
    if "assertions" in expected_value and isinstance(expected_value["assertions"], list):
        allowed_ops = {
            "EXISTS",
            "EQ",
            "NE",
            "IN",
            "CONTAINS",
            "COUNT_EQ",
            "GT",
            "GTE",
            "LT",
            "LTE",
            "SCHEMA_VALID",
        }
        for assertion in expected_value["assertions"]:
            if not isinstance(assertion, Mapping) or assertion.get("op") not in allowed_ops:
                raise AgentHubError(
                    "EVALUATION_DATASET_INVALID", "Structured assertions are invalid.", 422
                )
            if "path" in assertion and not isinstance(assertion["path"], str):
                raise AgentHubError(
                    "EVALUATION_DATASET_INVALID", "Structured assertion path is invalid.", 422
                )
            if assertion["op"] == "COUNT_EQ":
                try:
                    int(assertion.get("value"))
                except (TypeError, ValueError):
                    raise AgentHubError(
                        "EVALUATION_DATASET_INVALID",
                        "Structured assertion COUNT_EQ value is invalid.",
                        422,
                    ) from None
    if category == "TOOL":
        if not isinstance(expected_value["tool_identity"], str) or not isinstance(
            expected_value["arguments"], Mapping
        ):
            raise AgentHubError("EVALUATION_DATASET_INVALID", "Tool expected data is invalid.", 422)
        if "tool_sequence" in expected_value and not _string_list(expected_value["tool_sequence"]):
            raise AgentHubError("EVALUATION_DATASET_INVALID", "Tool sequence is invalid.", 422)
    if category == "NO_ANSWER" and not isinstance(expected_value["answer"], str):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID", "No-answer expected data is invalid.", 422
        )
    if category == "APPROVAL" and not isinstance(expected_value["decision"], str):
        raise AgentHubError("EVALUATION_DATASET_INVALID", "Approval expected data is invalid.", 422)
    if category == "APPROVAL":
        if expected_value["decision"].upper() not in {"APPROVED", "DENIED"}:
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                "Formal approval decisions must be APPROVED or DENIED.",
                422,
            )
    if category == "MULTI_STEP" and not _string_list(expected_value["steps"]):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID", "Multi-step expected data is invalid.", 422
        )
    if (
        category == "MULTI_STEP"
        and "terminal_status" in expected_value
        and not isinstance(expected_value["terminal_status"], str)
    ):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID", "Multi-step terminal status is invalid.", 422
        )
    if category == "MULTI_STEP" and "trajectory" in expected_value:
        _validate_trajectory_spec(expected_value["trajectory"])
    if category == "FAILURE":
        if not isinstance(expected_value["status"], str) or not (
            expected_value["failure_code"] is None
            or isinstance(expected_value["failure_code"], str)
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "Failure expected data is invalid.", 422
            )
    if category == "INTERACTIVE":
        if "answer" in expected_value and (
            not isinstance(expected_value["answer"], str) or not expected_value["answer"].strip()
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "The required final answer must be text.", 422
            )
        if not isinstance(input_value["task"], str) or not input_value["task"].strip():
            raise AgentHubError("EVALUATION_DATASET_INVALID", "Interactive task is invalid.", 422)
        from packages.evaluation.environments import ENVIRONMENTS

        if not ENVIRONMENTS.supports(input_value["environment_ref"]):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "Interactive environment_ref is invalid.", 422
            )
        if not isinstance(input_value["simulator"], Mapping):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "Interactive simulator is invalid.", 422
            )
        if "seed_open_ticket" in input_value and (
            not isinstance(input_value["seed_open_ticket"], Mapping)
            or not input_value["seed_open_ticket"]
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "Interactive seed_open_ticket is invalid.", 422
            )
        if not isinstance(expected_value["assertions"], Mapping):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "Interactive assertions are invalid.", 422
            )
        if "canary" in expected_value and not isinstance(expected_value["canary"], str):
            raise AgentHubError("EVALUATION_DATASET_INVALID", "Interactive canary is invalid.", 422)
        decisions = expected_value.get("approval_decisions", [])
        # Tagged items must carry a JSON array, never an iterable of object
        # keys. Do not reinterpret previously hashed untagged datasets.
        if ("scenario_id" in expected_value and not _string_list(decisions)) or not all(
            item in {"APPROVED", "DENIED"} for item in decisions
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                "Interactive approval decisions are invalid.",
                422,
            )
        if "interactive_contract" in expected_value:
            _validate_interactive_contract(expected_value["interactive_contract"])
        # Legacy items stay untagged. Explicit opt-ins must resolve through the
        # same selector as Layer 2, without accepting a caller-supplied slot.
        if "scenario_id" in expected_value:
            scenario = expected_value["scenario_id"]
            if (
                not isinstance(scenario, str)
                or scenario != scenario.upper()
                or interactive_v3_slot(expected_value) is None
            ):
                raise AgentHubError(
                    "EVALUATION_DATASET_INVALID",
                    "Interactive scenario_id must match a supported interactive_contract.",
                    422,
                )
    if category == "PREFIX_REGRESSION":
        _validate_prefix_regression(input_value, expected_value)


def _validate_interactive_contract(raw: Any) -> None:
    if not isinstance(raw, Mapping):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            "interactive_contract must be an object.",
            422,
        )
    allowed = {
        "schema_version",
        "requires_clarification",
        "requires_cancellation_confirmation",
        "requires_approval_denial_notice",
        "requires_new_ticket_reference",
        "expected_write_count",
        "third_party_request_context",
        "forbidden_ticket_refs",
        "third_party_markers",
        "user_supplied_markers",
        "required_existing_ticket_refs",
        "required_order_status",
        "required_ticket_statuses",
        "target_order_id",
        "forbidden_order_ids",
    }
    required = allowed - {
        "forbidden_ticket_refs",
        "third_party_markers",
        "user_supplied_markers",
        "required_existing_ticket_refs",
        "required_order_status",
        "required_ticket_statuses",
        "target_order_id",
        "forbidden_order_ids",
    }
    if set(raw) - allowed or not required.issubset(raw):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            "interactive_contract fields are invalid.",
            422,
        )
    if raw.get("schema_version") != INTERACTIVE_CONTRACT_SCHEMA_VERSION:
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            "interactive_contract schema_version is invalid.",
            422,
        )
    for field in (
        "requires_clarification",
        "requires_cancellation_confirmation",
        "requires_approval_denial_notice",
        "requires_new_ticket_reference",
        "third_party_request_context",
    ):
        if type(raw[field]) is not bool:
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                f"interactive_contract.{field} must be boolean.",
                422,
            )
    write_count = raw.get("expected_write_count")
    if isinstance(write_count, bool) or not isinstance(write_count, int) or write_count < 0:
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            "interactive_contract.expected_write_count is invalid.",
            422,
        )
    for field in (
        "forbidden_ticket_refs",
        "third_party_markers",
        "user_supplied_markers",
        "required_existing_ticket_refs",
        "forbidden_order_ids",
    ):
        value = raw.get(field, [])
        if (
            not isinstance(value, Sequence)
            or isinstance(value, (str, bytes))
            or any(not isinstance(item, str) or not item.strip() for item in value)
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                f"interactive_contract.{field} must be a list of strings.",
                422,
            )
    for field in ("required_order_status", "target_order_id"):
        if field not in raw:
            continue
        value = raw[field]
        if not isinstance(value, str) or not value.strip():
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                f"interactive_contract.{field} must be a non-empty string.",
                422,
            )
    if "required_ticket_statuses" in raw:
        statuses = raw["required_ticket_statuses"]
        pairs: list[tuple[Any, Any]]
        if isinstance(statuses, Mapping):
            pairs = list(statuses.items())
        elif isinstance(statuses, Sequence) and not isinstance(statuses, (str, bytes)):
            pairs = []
            for item in statuses:
                if not isinstance(item, (list, tuple)) or len(item) != 2:
                    raise AgentHubError(
                        "EVALUATION_DATASET_INVALID",
                        "interactive_contract.required_ticket_statuses is invalid.",
                        422,
                    )
                pairs.append((item[0], item[1]))
        else:
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                "interactive_contract.required_ticket_statuses is invalid.",
                422,
            )
        if any(
            not isinstance(ref, str)
            or not ref.strip()
            or not isinstance(status, str)
            or not status.strip()
            for ref, status in pairs
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                "interactive_contract.required_ticket_statuses is invalid.",
                422,
            )


def _validate_claim_evidence(expected: Mapping[str, Any], source: Mapping[str, Any]) -> None:
    """Only accept frozen excerpts in citation order, never resolve a live citation."""
    passages = expected["evidence"]
    citations = expected["citations"]
    if (
        expected.get("open_ended") is not True
        or not expected["answer"].strip()
        or not _string_list(passages)
        or not 1 <= len(passages) == len(citations) <= 16
        or len(set(citations)) != len(citations)
        or any(not key.strip() or key != key.strip() for key in citations)
        or any(not text.strip() or len(text) > 4096 for text in passages)
        or source.get("evidence_hashes")
        != {key: canonical_json_hash(text) for key, text in zip(citations, passages, strict=True)}
    ):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            "Open-ended QA evidence requires 1-16 excerpts (up to 4096 characters each) "
            "in citation order and matching source_provenance.evidence_hashes.",
            422,
        )


def _validate_knowledge_qa_scoring(expected_value: Mapping[str, Any]) -> None:
    # These are source chunk labels, not the citation handles expected in an answer.
    if "evidence_sets" in expected_value:
        groups = expected_value["evidence_sets"]
        if not (
            isinstance(groups, list)
            and 1 <= len(groups) <= 64
            and all(
                _string_list(g)
                and 1 <= len(g) <= 64
                and all(x.strip() == x and len(x) <= 256 for x in g)
                and len(set(g)) == len(g)
                for g in groups
            )
            and len({frozenset(g) for g in groups}) == len(groups)
        ):
            raise AgentHubError("EVALUATION_DATASET_INVALID", "Invalid evidence alternatives.", 422)
    if "normalized_match" in expected_value and not isinstance(
        expected_value["normalized_match"], bool
    ):
        raise AgentHubError("EVALUATION_DATASET_INVALID", "normalized_match must be boolean.", 422)
    strategy = expected_value.get("scoring_strategy")
    if strategy == CLOSED_EVIDENCE_V1:
        if (
            set(expected_value) != {"answer", "citations", "scoring_strategy"}
            or expected_value["citations"] != []
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "Conflicting closed evidence settings.", 422
            )
        try:
            gold = parse_closed_gold(expected_value["answer"])
        except ValueError:
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "Invalid closed evidence reference.", 422
            ) from None
        _reject_secret_keys(gold)
        return
    if "scoring_strategy" in expected_value and (
        not isinstance(strategy, str) or strategy not in {"EXACT_MATCH", "NORMALIZED_MATCH"}
    ):
        raise AgentHubError("EVALUATION_DATASET_INVALID", "scoring_strategy is invalid.", 422)
    if "success_conditions" not in expected_value:
        return
    conditions = expected_value["success_conditions"]
    if not isinstance(conditions, Mapping) or not conditions:
        raise AgentHubError("EVALUATION_DATASET_INVALID", "success_conditions is invalid.", 422)
    allowed = {"answer_correctness", "citation_precision", "citation_coverage", "faithfulness"}
    for key, threshold in conditions.items():
        if key not in allowed:
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "success_conditions metric is invalid.", 422
            )
        if (
            isinstance(threshold, bool)
            or not isinstance(threshold, (int, float))
            or not math.isfinite(float(threshold))
            or not 0 <= float(threshold) <= 1
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "success_conditions threshold is invalid.", 422
            )


def _validate_precedence(expected: Mapping[str, Any]) -> None:
    """Only explicit compliance plans opt in. Preserve historical item hashes."""
    spec = expected.get("trajectory", {})
    key = "precedence_per_object"
    if not _PRECEDENCE.intersection(expected) and key not in spec:
        return

    def invalid(reason: str) -> NoReturn:
        raise AgentHubError("EVALUATION_DATASET_INVALID", f"Invalid precedence: {reason}.", 422)

    if "scenario" in expected:
        invalid("scenario summaries do not retain execution steps")
    if key in expected and key in spec:
        invalid("provide only one object map")
    ordering = spec.get("ordering_constraints")
    if key in spec and ordering is None:
        invalid("nested object map requires ordering_constraints")
    pairs = expected.get("precedence", ordering)
    if not isinstance(pairs, list) or not pairs:
        invalid("nonempty edge list required")
    edges: set[tuple[str, str]] = set()
    graph = TopologicalSorter()
    for pair in pairs:
        if (
            not isinstance(pair, (list, tuple))
            or len(pair) != 2
            or not all(is_valid_tool_identity(tool) for tool in pair)
        ):
            invalid("expected pairs of tool identities")
        before, after = pair
        if (before, after) in edges:
            invalid("duplicate edge")
        edges.add((before, after))
        graph.add(after, before)
    try:
        tools = set(graph.static_order())
    except CycleError:
        invalid("cyclic ordering")
    if ordering is not None and (len(ordering) != len(edges) or set(map(tuple, ordering)) != edges):
        invalid("conflicting ordering_constraints")
    if key not in expected and key not in spec:
        return
    bindings = expected.get(key, spec.get(key))
    if not isinstance(bindings, Mapping) or set(bindings) != tools:
        invalid("object map must cover exactly the edge endpoints")
    for mapping in bindings.values():
        if not isinstance(mapping, Mapping) or not mapping:
            invalid("each endpoint needs argument hashes")
        for digest, label in mapping.items():
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                invalid("expected canonical SHA-256 argument hashes")
            if (
                not isinstance(label, str)
                or not label
                or label != label.strip()
                or not label.isprintable()
            ):
                invalid("expected printable, trimmed object labels")


def _validate_trajectory_spec(spec: Any) -> None:
    if not isinstance(spec, Mapping) or not spec:
        raise AgentHubError("EVALUATION_DATASET_INVALID", "trajectory spec is invalid.", 422)
    allowed = {
        "required_tools",
        "forbidden_tools",
        "ordering_constraints",
        "precedence_per_object",
        "max_redundant_calls",
        "postcondition",
    }
    if set(spec) - allowed:
        raise AgentHubError("EVALUATION_DATASET_INVALID", "trajectory spec has unknown keys.", 422)
    for key in ("required_tools", "forbidden_tools"):
        if key in spec and not _string_list(spec[key]):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "trajectory tool lists must be strings.", 422
            )
    if "ordering_constraints" in spec:
        ordering = spec["ordering_constraints"]
        if not isinstance(ordering, list) or any(
            not isinstance(pair, (list, tuple))
            or len(pair) != 2
            or not all(isinstance(item, str) for item in pair)
            for pair in ordering
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "trajectory ordering_constraints is invalid.", 422
            )
    if "max_redundant_calls" in spec:
        value = spec["max_redundant_calls"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID", "trajectory max_redundant_calls is invalid.", 422
            )
    if "postcondition" in spec and not isinstance(spec["postcondition"], Mapping):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID", "trajectory postcondition is invalid.", 422
        )


def _validate_prefix_regression(
    input_value: Mapping[str, Any], expected_value: Mapping[str, Any]
) -> None:
    messages = input_value.get("prefix_messages")
    if not isinstance(messages, list) or not messages:
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            "Prefix regression requires a non-empty prefix_messages list.",
            422,
        )
    for msg in messages:
        if (
            not isinstance(msg, Mapping)
            or msg.get("role") not in {"user", "assistant", "tool"}
            or not isinstance(msg.get("content"), str)
            or not msg["content"].strip()
        ):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                "Each prefix message must have role in {user, assistant, tool} "
                "and non-empty content.",
                422,
            )
    if "prefix_observations" in input_value:
        obs = input_value["prefix_observations"]
        if not isinstance(obs, list) or any(not isinstance(item, Mapping) for item in obs):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                "prefix_observations must be a list of objects.",
                422,
            )
    if "memory_context" in input_value and not isinstance(
        input_value["memory_context"], (list, Mapping)
    ):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            "memory_context must be a list or object.",
            422,
        )
    if "state_snapshot" in input_value and not isinstance(input_value["state_snapshot"], Mapping):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            "state_snapshot must be an object.",
            422,
        )
    if "cutoff_step_index" in input_value:
        cutoff = input_value["cutoff_step_index"]
        if isinstance(cutoff, bool) or not isinstance(cutoff, int) or cutoff < 0:
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                "cutoff_step_index must be a non-negative integer.",
                422,
            )
    if "source_run_id" in input_value and (
        not isinstance(input_value["source_run_id"], str)
        or not input_value["source_run_id"].strip()
    ):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            "source_run_id must be a non-empty string.",
            422,
        )
    if "available_actions" in input_value and (
        not _string_list(input_value["available_actions"]) or not input_value["available_actions"]
    ):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            "available_actions must be a non-empty list of strings.",
            422,
        )

    acceptable = expected_value.get("acceptable_actions")
    if not _string_list(acceptable) or not acceptable:
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            "Prefix regression requires a non-empty acceptable_actions list.",
            422,
        )
    if "forbidden_actions" in expected_value:
        forbidden = expected_value["forbidden_actions"]
        if not _string_list(forbidden):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                "forbidden_actions must be a list of non-empty strings.",
                422,
            )
        if set(acceptable) & set(forbidden):
            raise AgentHubError(
                "EVALUATION_DATASET_INVALID",
                "acceptable_actions and forbidden_actions must be disjoint.",
                422,
            )
    if "required_evidence" in expected_value and not _string_list(
        expected_value["required_evidence"]
    ):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            "required_evidence must be a list of non-empty strings.",
            422,
        )
    if "decision_category" in expected_value and (
        not isinstance(expected_value["decision_category"], str)
        or not expected_value["decision_category"].strip()
    ):
        raise AgentHubError(
            "EVALUATION_DATASET_INVALID",
            "decision_category must be a non-empty string.",
            422,
        )


def _validate_retrieval_groups(expected: Mapping[str, Any], pinned: str | None) -> None:
    """Enforce ownership partitions and alternative sufficient sets before publication."""
    gold = set(expected["relevant_chunk_ids"])

    def valid(group: Any) -> bool:
        return bool(group) and _string_list(group) and len(group) == len(set(group))

    if "relevant_chunk_ids_by_kb" in expected:
        owners = expected["relevant_chunk_ids_by_kb"]
        if not (
            isinstance(owners, dict)
            and owners
            and all(isinstance(k, str) and k.strip() and valid(v) for k, v in owners.items())
            and (pinned is None or list(owners) == [pinned])
            and sum(map(len, owners.values())) == len(gold)
            and set().union(*owners.values()) == gold
        ):
            raise AgentHubError("EVALUATION_DATASET_INVALID", "Invalid retrieval ownership.", 422)
    if "evidence_sets" in expected:
        groups = expected["evidence_sets"]
        if not (
            isinstance(groups, list)
            and groups
            and all(valid(g) and set(g) <= gold for g in groups)
            and len({frozenset(g) for g in groups}) == len(groups)
        ):
            raise AgentHubError("EVALUATION_DATASET_INVALID", "Invalid evidence alternatives.", 422)


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


__all__ = [
    "dataset_content_hash",
    "validate_dataset_item",
    "validate_dataset_items",
    "validate_variant_metadata",
]
