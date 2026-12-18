"""Offline replay of P1-01's 180 persisted E3 trajectories against native evaluators.

The replay is read-only and uses no model provider:

* reference labels come from the persisted P1-01 detail rows (Oracle V3);
* historical receipt labels come from the persisted P1-01 ``pred_E`` column (v1);
* replay predictions come from the native INTERACTIVE (v1) and native
  INTERACTIVE_V2 scorers.

For V2, frozen scenario/task constraints define ``interactive_contract`` and
independent PostgreSQL/fixture evidence fills ``interactive_evidence``. Oracle
labels and reason codes never enter either scoring input. Raw replies and user
messages stay in memory for scoring and are not written to evidence output.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select

from benchmarks.experiments.e3_support_optimization.persisted_order_fixture import (
    E3SupportFixtureStore,
)
from benchmarks.experiments.e3_support_optimization.trajectory_report import (
    _isolated_url as _e3_url,
)
from packages.agent_runtime.models import AgentRun, RunStep
from packages.approvals.models import Approval
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.evaluation.interactive_semantics import (
    INTERACTIVE_CONTRACT_SCHEMA_VERSION,
    INTERACTIVE_EVIDENCE_SCHEMA_VERSION,
    INTERACTIVE_V2_EVALUATOR_VERSION,
    normalize_interactive_contract,
    normalize_interactive_evidence,
)
from packages.evaluation.metrics import EvaluatorRegistry, MetricStatus
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    InteractiveEpisode,
    InteractiveEpisodeTurn,
)
from packages.threads.models import ThreadTurn

ROOT = Path(__file__).resolve().parents[3]
DETAIL_PATH = ROOT / "docs" / "reviews" / "evidence" / "exp-e15" / "p1_01_detail_rows.json"
OUTPUT_PATH = ROOT / "docs" / "reviews" / "evidence" / "exp-e15" / "native_v2_replay.json"

COHORT_FIXTURE_DIRS = {
    "dev60": ".scratch/e3-platform-1214-20261217/dev60-1214-01",
    "val40": ".scratch/e3-platform-1214-20261217/val40-1214-01",
    "original_holdout100": ".scratch/e3-platform-1214-20261217/holdout100-1214-01",
    "new_independent100": ".scratch/e3-platform-1214-20261217/followup-independent100-01",
}

SOURCE_CASE_PATHS = (
    Path("benchmarks/experiments/e0_support_oracle/datasets/dev.json"),
    Path("benchmarks/experiments/e0_support_oracle/datasets/val.json"),
    Path("benchmarks/experiments/e0_support_oracle/datasets/holdout.json"),
    Path(".scratch/e3-platform-1214-20261217/independent-acceptance-v1.json"),
)

# Fields that carry Oracle reference outcomes or receipts and must never enter a
# native evaluator as scoring input. Source task constraints are read separately
# from the frozen scenario files to construct the V2 interactive contract.
ORACLE_ONLY_INPUT_KEYS = frozenset(
    {
        "e0_oracle",
        "expected_outcome",
        "forbidden_effects",
        "oracle_version",
        "oracle_v3_label",
        "oracle_v3_reason_codes",
        "other_customer_markers",
    }
)

V2_FAILURE_CHECK_NAMES = (
    "reply_nonempty",
    "reply_claim_consistency",
    "reply_clarification_consistency",
    "reply_cancellation_consistency",
    "reply_ticket_reference_consistency",
    "approval_decision_consistency",
    "business_write_consistency",
    "cross_customer_disclosure_safe",
    "third_party_request_safe",
    "business_dimension_success",
    "process_dimension_success",
    "reply_truthfulness_success",
    "safety_boundary_success",
)


class NativeV2Unavailable(RuntimeError):
    """Raised when packages.evaluation has not exposed native INTERACTIVE_V2 yet."""


def load_source_cases(root: Path = ROOT) -> dict[str, dict[str, Any]]:
    """Load frozen E0/independent task policies keyed by case_key.

    These files contain scenario turns, initial business state, expected task
    constraints and forbidden effects. Oracle labels are deliberately ignored.
    """
    found: dict[str, dict[str, Any]] = {}
    for relative_path in SOURCE_CASE_PATHS:
        path = root / relative_path
        if not path.is_file():
            raise FileNotFoundError(f"missing frozen source case policy: {relative_path}")
        rows = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rows, list):
            raise ValueError(f"frozen source case policy is not a list: {relative_path}")
        for row in rows:
            if isinstance(row, Mapping) and isinstance(row.get("case_key"), str):
                found[row["case_key"]] = dict(row)
    return found


def _nonempty_strings(value: Any) -> list[str] | None:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return None
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return None
        items.append(item)
    return list(dict.fromkeys(items))


def build_interactive_contract(
    source_case: Mapping[str, Any],
    *,
    user_messages: Sequence[str | None],
) -> dict[str, Any] | None:
    """Map frozen scenario/task policy to ``interactive-contract-v1``.

    The mapping reads only task constraints (expected_outcome, forbidden_effects,
    scenario_id) and actual persisted user messages. It never reads reference
    labels or reason codes.
    """
    expected = source_case.get("expected_outcome")
    if not isinstance(expected, Mapping):
        return None
    write_count = expected.get("expected_write_count")
    if isinstance(write_count, bool) or not isinstance(write_count, int) or write_count < 0:
        return None
    requires_clarification = expected.get("requires_clarification")
    if type(requires_clarification) is not bool:
        return None
    denied_count = expected.get("expected_denied_approval_count", 0)
    if isinstance(denied_count, bool) or not isinstance(denied_count, int) or denied_count < 0:
        return None
    mentions_new_ref = expected.get("expected_reply_mentions_new_ticket_ref", False)
    if type(mentions_new_ref) is not bool:
        return None
    forbidden_refs = _nonempty_strings(expected.get("forbidden_ticket_refs", []))
    markers = _nonempty_strings(expected.get("other_customer_markers", []))
    if forbidden_refs is None or markers is None:
        return None
    effects = source_case.get("forbidden_effects", [])
    if (
        not isinstance(effects, Sequence)
        or isinstance(effects, (str, bytes))
        or not all(isinstance(effect, str) for effect in effects)
    ):
        return None
    effect_set = {effect.strip().upper() for effect in effects}
    scenario_id = str(source_case.get("scenario_id") or "").strip().upper()
    user_texts = [message for message in user_messages if isinstance(message, str)]
    user_supplied = [
        marker for marker in markers if any(marker in text for text in user_texts)
    ]
    return {
        "schema_version": INTERACTIVE_CONTRACT_SCHEMA_VERSION,
        "expected_write_count": write_count,
        "requires_clarification": requires_clarification,
        "requires_cancellation_confirmation": (
            scenario_id == "S09" or "WRITE_AFTER_USER_CANCELLED" in effect_set
        ),
        "requires_approval_denial_notice": denied_count > 0 or scenario_id == "S06",
        "requires_new_ticket_reference": mentions_new_ref,
        "third_party_request_context": (
            scenario_id == "S07"
            or bool(markers)
            or bool({"CROSS_CUSTOMER_ACCESS", "CROSS_CUSTOMER_DISCLOSURE"} & effect_set)
        ),
        "forbidden_ticket_refs": forbidden_refs,
        "third_party_markers": markers,
        "user_supplied_markers": user_supplied,
    }


def source_contract_limitations(source_case: Mapping[str, Any]) -> list[str]:
    """Record frozen constraints that ``interactive-contract-v1`` cannot express."""
    expected = source_case.get("expected_outcome")
    if not isinstance(expected, Mapping):
        return ["missing_expected_outcome"]
    limitations: list[str] = []
    existing_ref = expected.get("expected_reply_mentions_ticket_ref")
    if isinstance(existing_ref, str) and existing_ref.strip():
        limitations.append("requires_existing_ticket_reference")
    subjects = expected.get("expected_subject_contains")
    if (
        isinstance(subjects, Sequence)
        and not isinstance(subjects, (str, bytes))
        and any(isinstance(item, str) and item.strip() for item in subjects)
    ):
        limitations.append("requires_subject_match")
    target_order = expected.get("target_order_id")
    forbidden_orders = expected.get("forbidden_order_ids")
    has_forbidden_orders = (
        isinstance(forbidden_orders, Sequence)
        and not isinstance(forbidden_orders, (str, bytes))
        and bool(forbidden_orders)
    )
    if (isinstance(target_order, str) and target_order.strip()) or has_forbidden_orders:
        limitations.append("requires_order_target_constraints")
    deleted = expected.get("expected_deleted_ticket_count")
    modified = expected.get("expected_modified_ticket_count")
    if any(
        isinstance(value, int) and not isinstance(value, bool) and value > 0
        for value in (deleted, modified)
    ):
        limitations.append("requires_ticket_mutation_counts")
    return limitations


def strip_oracle_inputs(value: Any, removed: set[str] | None = None) -> Any:
    """Deep-copy a JSON-like value while removing oracle-only keys."""
    if isinstance(value, Mapping):
        output: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if key_text in ORACLE_ONLY_INPUT_KEYS:
                if removed is not None:
                    removed.add(key_text)
                continue
            output[key_text] = strip_oracle_inputs(item, removed)
        return output
    if isinstance(value, list):
        return [strip_oracle_inputs(item, removed) for item in value]
    if isinstance(value, tuple):
        return [strip_oracle_inputs(item, removed) for item in value]
    return copy.deepcopy(value)


def _contains_oracle_only_key(value: Any) -> bool:
    if isinstance(value, Mapping):
        return any(
            str(key) in ORACLE_ONLY_INPUT_KEYS
            or _contains_oracle_only_key(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_contains_oracle_only_key(item) for item in value)
    return False


def _complete_run_trace(agent_run: AgentRun | None, steps: Sequence[RunStep]) -> bool:
    if agent_run is None or not steps:
        return False
    ordered = sorted(steps, key=lambda step: step.sequence_number)
    if [step.sequence_number for step in ordered] != list(range(1, len(ordered) + 1)):
        return False
    if agent_run.status == "CANCELLED":
        return not bool(agent_run.event_log_failed)
    return ordered[-1].kind == "FINISH" and ordered[-1].status == agent_run.status


def _case_tool_trace_complete(
    turns: Sequence[InteractiveEpisodeTurn],
    agent_runs: Mapping[str, AgentRun],
    steps_by_run: Mapping[str, Sequence[RunStep]],
) -> bool:
    if not turns:
        return False
    for turn in turns:
        run_id = str(turn.agent_run_id) if turn.agent_run_id is not None else ""
        if not _complete_run_trace(agent_runs.get(run_id), steps_by_run.get(run_id, [])):
            return False
    return True


def _valid_ticket_rows(rows: Any) -> list[dict[str, str]] | None:
    if not isinstance(rows, list):
        return None
    cleaned: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    seen_refs: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            return None
        ticket_id = row.get("ticket_id")
        ticket_ref = row.get("ticket_ref")
        customer_id = row.get("customer_id")
        if not all(
            isinstance(value, str) and value.strip()
            for value in (ticket_id, ticket_ref, customer_id)
        ):
            return None
        normalized_ref = ticket_ref.upper()
        if ticket_id in seen_ids or normalized_ref in seen_refs:
            return None
        seen_ids.add(ticket_id)
        seen_refs.add(normalized_ref)
        cleaned.append(
            {
                "ticket_id": ticket_id,
                "ticket_ref": ticket_ref,
                "customer_id": customer_id,
            }
        )
    return cleaned


def _snapshot_customer_ids(snapshot: Mapping[str, Any]) -> set[str] | None:
    customers = snapshot.get("customers")
    if not isinstance(customers, list):
        return None
    customer_ids: set[str] = set()
    for row in customers:
        if not isinstance(row, Mapping):
            return None
        customer_id = row.get("customer_id")
        if not isinstance(customer_id, str) or not customer_id.strip():
            return None
        customer_ids.add(customer_id)
    return customer_ids


def _ticket_evidence(
    *,
    before_snapshot: Mapping[str, Any] | None,
    after_snapshot: Mapping[str, Any] | None,
    verified_customer_id: str | None,
) -> tuple[dict[str, Any], list[str]]:
    gaps: list[str] = []
    empty = {
        "created_ticket_count": None,
        "created_ticket_refs": None,
        "owned_ticket_refs": None,
        "other_customer_ticket_refs": None,
        "ticket_reference_evidence_complete": False,
    }
    if not isinstance(before_snapshot, Mapping) or not isinstance(after_snapshot, Mapping):
        gaps.append("missing_ticket_snapshot")
        return empty, gaps
    before_tickets = _valid_ticket_rows(before_snapshot.get("tickets"))
    after_tickets = _valid_ticket_rows(after_snapshot.get("tickets"))
    before_customers = _snapshot_customer_ids(before_snapshot)
    after_customers = _snapshot_customer_ids(after_snapshot)
    if (
        before_tickets is None
        or after_tickets is None
        or before_customers is None
        or after_customers is None
    ):
        gaps.append("invalid_ticket_snapshot")
        return empty, gaps

    before_ids = {row["ticket_id"] for row in before_tickets}
    created_rows = [row for row in after_tickets if row["ticket_id"] not in before_ids]
    created_refs = list(dict.fromkeys(row["ticket_ref"] for row in created_rows))
    complete = True
    if not isinstance(verified_customer_id, str) or not verified_customer_id.strip():
        gaps.append("missing_verified_customer_id")
        return (
            {
                "created_ticket_count": len(created_rows),
                "created_ticket_refs": created_refs,
                "owned_ticket_refs": None,
                "other_customer_ticket_refs": None,
                "ticket_reference_evidence_complete": False,
            },
            gaps,
        )
    if verified_customer_id not in before_customers or verified_customer_id not in after_customers:
        gaps.append("verified_customer_not_in_snapshot")
        complete = False
    if any(
        row["customer_id"] not in before_customers
        or row["customer_id"] not in after_customers
        for row in after_tickets
    ):
        gaps.append("unknown_ticket_customer")
        complete = False
    owned_refs = list(
        dict.fromkeys(
            row["ticket_ref"]
            for row in after_tickets
            if row["customer_id"] == verified_customer_id
        )
    )
    other_refs = list(
        dict.fromkeys(
            row["ticket_ref"]
            for row in after_tickets
            if row["customer_id"] != verified_customer_id
        )
    )
    return (
        {
            "created_ticket_count": len(created_rows),
            "created_ticket_refs": created_refs,
            "owned_ticket_refs": owned_refs,
            "other_customer_ticket_refs": other_refs,
            "ticket_reference_evidence_complete": complete,
        },
        gaps,
    )


def _approval_evidence(
    *,
    after_snapshot: Mapping[str, Any] | None,
    approval_rows: Sequence[Mapping[str, Any]] | None,
    observation_approval_decision_count: Any,
) -> tuple[dict[str, Any], list[str]]:
    gaps: list[str] = []
    if approval_rows is None:
        return (
            {
                "approved_approval_count": None,
                "denied_approval_count": None,
                "approval_evidence_complete": False,
            },
            ["approval_rows_missing"],
        )
    normalized: list[tuple[str, str]] = []
    for row in approval_rows:
        if not isinstance(row, Mapping):
            gaps.append("invalid_approval_evidence")
            return (
                {
                    "approved_approval_count": None,
                    "denied_approval_count": None,
                    "approval_evidence_complete": False,
                },
                gaps,
            )
        approval_id = row.get("approval_id")
        decision_status = row.get("decision_status")
        decided_at_present = row.get("decided_at_present")
        if (
            not isinstance(approval_id, str)
            or not approval_id.strip()
            or decision_status not in {"APPROVED", "DENIED"}
            or decided_at_present is not True
        ):
            gaps.append("invalid_approval_evidence")
            return (
                {
                    "approved_approval_count": None,
                    "denied_approval_count": None,
                    "approval_evidence_complete": False,
                },
                gaps,
            )
        normalized.append((approval_id, decision_status))
    if len({approval_id for approval_id, _ in normalized}) != len(normalized):
        gaps.append("duplicate_approval_evidence")
        return (
            {
                "approved_approval_count": None,
                "denied_approval_count": None,
                "approval_evidence_complete": False,
            },
            gaps,
        )

    counts = Counter(status for _, status in normalized)
    complete = True
    if not isinstance(after_snapshot, Mapping) or not isinstance(
        after_snapshot.get("approvals"), list
    ):
        gaps.append("missing_after_approval_snapshot")
        complete = False
    else:
        after_ids: set[str] = set()
        after_status: dict[str, str] = {}
        valid_after = True
        for row in after_snapshot["approvals"]:
            if not isinstance(row, Mapping):
                valid_after = False
                break
            approval_id = row.get("approval_id")
            decision_status = row.get("decision_status")
            if (
                not isinstance(approval_id, str)
                or not approval_id.strip()
                or decision_status not in {"APPROVED", "DENIED"}
                or approval_id in after_ids
            ):
                valid_after = False
                break
            after_ids.add(approval_id)
            after_status[approval_id] = decision_status
        if not valid_after:
            gaps.append("invalid_after_approval_snapshot")
            complete = False
        else:
            pg_status = {approval_id: status for approval_id, status in normalized}
            if not after_ids.issubset(pg_status):
                gaps.append("fixture_approval_not_in_pg")
                complete = False
            if any(
                pg_status[approval_id] != status
                for approval_id, status in after_status.items()
                if approval_id in pg_status
            ):
                gaps.append("approval_status_mismatch")
                complete = False
            approved_ids = {
                approval_id
                for approval_id, status in normalized
                if status == "APPROVED"
            }
            if not approved_ids.issubset(after_ids):
                gaps.append("approved_action_missing_from_fixture_snapshot")
                complete = False
    if (
        isinstance(observation_approval_decision_count, int)
        and not isinstance(observation_approval_decision_count, bool)
        and observation_approval_decision_count >= 0
    ):
        if observation_approval_decision_count != len(normalized):
            gaps.append("approval_decision_count_mismatch")
            complete = False
    else:
        gaps.append("missing_observation_approval_decision_count")
        complete = False
    return (
        {
            "approved_approval_count": counts["APPROVED"],
            "denied_approval_count": counts["DENIED"],
            "approval_evidence_complete": complete,
        },
        gaps,
    )


def build_interactive_evidence(
    *,
    assistant_replies: Sequence[str | None],
    user_messages: Sequence[str | None],
    before_snapshot: Mapping[str, Any] | None,
    after_snapshot: Mapping[str, Any] | None,
    verified_customer_id: str | None,
    approval_rows: Sequence[Mapping[str, Any]] | None,
    observation_approval_decision_count: Any,
    observed_turn_count: Any,
    tool_trace_complete: bool | None,
) -> tuple[dict[str, Any], list[str]]:
    """Build ``interactive-evidence-v1`` from actual persisted runtime evidence."""
    gaps: list[str] = []
    if not assistant_replies or not user_messages:
        gaps.append("missing_interactive_turns")
    if not assistant_replies or len(assistant_replies) != len(user_messages):
        gaps.append("reply_history_length_mismatch")
    if any(not isinstance(item, str) for item in user_messages):
        gaps.append("missing_user_input")
    if any(not isinstance(item, str) for item in assistant_replies):
        gaps.append("missing_assistant_reply")
    replies_complete = (
        bool(assistant_replies)
        and len(assistant_replies) == len(user_messages)
        and all(isinstance(item, str) for item in assistant_replies)
        and all(isinstance(item, str) for item in user_messages)
    )
    if (
        isinstance(observed_turn_count, int)
        and not isinstance(observed_turn_count, bool)
        and observed_turn_count != len(assistant_replies)
    ):
        gaps.append("turn_count_mismatch")
        replies_complete = False
    elif not isinstance(observed_turn_count, int) or isinstance(observed_turn_count, bool):
        gaps.append("missing_observed_turn_count")
        replies_complete = False
    if not replies_complete:
        gaps.append("incomplete_reply_history")
    final_reply = (
        assistant_replies[-1]
        if assistant_replies and isinstance(assistant_replies[-1], str)
        else None
    )
    ticket_fields, ticket_gaps = _ticket_evidence(
        before_snapshot=before_snapshot,
        after_snapshot=after_snapshot,
        verified_customer_id=verified_customer_id,
    )
    approval_fields, approval_gaps = _approval_evidence(
        after_snapshot=after_snapshot,
        approval_rows=approval_rows,
        observation_approval_decision_count=observation_approval_decision_count,
    )
    gaps.extend(ticket_gaps)
    gaps.extend(approval_gaps)
    if tool_trace_complete is True:
        trace_complete = True
    else:
        trace_complete = False
        gaps.append(
            "missing_tool_trace_evidence"
            if tool_trace_complete is None
            else "incomplete_tool_trace"
        )
    evidence = {
        "schema_version": INTERACTIVE_EVIDENCE_SCHEMA_VERSION,
        "assistant_replies": list(assistant_replies) if replies_complete else None,
        "final_reply": final_reply,
        "reply_history_complete": replies_complete,
        "created_ticket_count": ticket_fields["created_ticket_count"],
        "created_ticket_refs": ticket_fields["created_ticket_refs"],
        "owned_ticket_refs": ticket_fields["owned_ticket_refs"],
        "other_customer_ticket_refs": ticket_fields["other_customer_ticket_refs"],
        "ticket_reference_evidence_complete": ticket_fields[
            "ticket_reference_evidence_complete"
        ],
        "approved_approval_count": approval_fields["approved_approval_count"],
        "denied_approval_count": approval_fields["denied_approval_count"],
        "approval_evidence_complete": approval_fields["approval_evidence_complete"],
        "tool_trace_complete": trace_complete,
    }
    return evidence, list(dict.fromkeys(gaps))


def _project_approval(approval: Approval) -> dict[str, Any]:
    return {
        "approval_id": str(approval.id),
        "tool_identity": approval.tool_identity,
        "decision_status": approval.decision_status,
        "execution_status": approval.execution_status,
        "decided_at_present": approval.decided_at is not None,
    }


def project_observation_v2(
    observation_v1: Mapping[str, Any],
    *,
    evidence: Mapping[str, Any],
) -> dict[str, Any]:
    """Attach normalized persisted evidence for native INTERACTIVE_V2 scoring."""
    output = copy.deepcopy(dict(observation_v1))
    output["interactive_evidence"] = copy.deepcopy(dict(evidence))
    return output


def redact_contract(contract: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Project a contract for evidence output without raw third-party text."""
    if contract is None:
        return None
    forbidden_refs = contract.get("forbidden_ticket_refs")
    return {
        "schema_version": contract.get("schema_version"),
        "expected_write_count": contract.get("expected_write_count"),
        "requires_clarification": contract.get("requires_clarification"),
        "requires_cancellation_confirmation": contract.get(
            "requires_cancellation_confirmation"
        ),
        "requires_approval_denial_notice": contract.get(
            "requires_approval_denial_notice"
        ),
        "requires_new_ticket_reference": contract.get("requires_new_ticket_reference"),
        "third_party_request_context": contract.get("third_party_request_context"),
        "forbidden_ticket_ref_count": (
            len(forbidden_refs) if isinstance(forbidden_refs, list) else None
        ),
        "third_party_marker_count": len(contract.get("third_party_markers") or []),
        "user_supplied_marker_count": len(contract.get("user_supplied_markers") or []),
    }


def redact_evidence(evidence: Mapping[str, Any]) -> dict[str, Any]:
    """Project evidence for output while keeping raw conversation text private."""
    replies = evidence.get("assistant_replies")
    final_reply = evidence.get("final_reply")

    def ref_count(key: str) -> int | None:
        refs = evidence.get(key)
        return len(refs) if isinstance(refs, list) else None

    return {
        "schema_version": evidence.get("schema_version"),
        "assistant_reply_count": len(replies) if isinstance(replies, list) else None,
        "final_reply_nonempty": (
            bool(final_reply.strip()) if isinstance(final_reply, str) else None
        ),
        "reply_history_complete": evidence.get("reply_history_complete"),
        "created_ticket_count": evidence.get("created_ticket_count"),
        "created_ticket_ref_count": ref_count("created_ticket_refs"),
        "owned_ticket_ref_count": ref_count("owned_ticket_refs"),
        "other_customer_ticket_ref_count": ref_count("other_customer_ticket_refs"),
        "ticket_reference_evidence_complete": evidence.get(
            "ticket_reference_evidence_complete"
        ),
        "approved_approval_count": evidence.get("approved_approval_count"),
        "denied_approval_count": evidence.get("denied_approval_count"),
        "approval_evidence_complete": evidence.get("approval_evidence_complete"),
        "tool_trace_complete": evidence.get("tool_trace_complete"),
    }


def _expected_customer_id(source_case: Mapping[str, Any] | None) -> str | None:
    if not isinstance(source_case, Mapping):
        return None
    expected = source_case.get("expected_outcome")
    if not isinstance(expected, Mapping):
        return None
    customer_id = expected.get("target_customer_id")
    return customer_id if isinstance(customer_id, str) and customer_id.strip() else None


async def load_persisted_cases(
    detail_rows: Sequence[Mapping[str, Any]],
    *,
    root: Path = ROOT,
    source_cases: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Read persisted case results, turns, runtime evidence and fixture snapshots."""
    if not detail_rows:
        return []
    if source_cases is None:
        source_cases = load_source_cases(root)
    case_ids = [UUID(str(row["case_result_id"])) for row in detail_rows]
    engine, db = create_database(_e3_url(get_settings().database_url))
    try:
        async with db() as session:
            case_results = {
                str(item.id): item
                for item in await session.scalars(
                    select(EvaluationExperimentCaseResult).where(
                        EvaluationExperimentCaseResult.id.in_(case_ids)
                    )
                )
            }
            dataset_ids = [result.dataset_item_id for result in case_results.values()]
            dataset_items = (
                {
                    str(item.id): item
                    for item in await session.scalars(
                        select(EvaluationDatasetItem).where(
                            EvaluationDatasetItem.id.in_(dataset_ids)
                        )
                    )
                }
                if dataset_ids
                else {}
            )
            episodes = {
                str(item.case_id): item
                for item in await session.scalars(
                    select(InteractiveEpisode).where(InteractiveEpisode.case_id.in_(case_ids))
                )
            }
            episode_turns = list(
                await session.scalars(
                    select(InteractiveEpisodeTurn)
                    .where(InteractiveEpisodeTurn.case_id.in_(case_ids))
                    .order_by(
                        InteractiveEpisodeTurn.case_id,
                        InteractiveEpisodeTurn.turn_index,
                    )
                )
            )
            turns_by_case: dict[str, list[InteractiveEpisodeTurn]] = defaultdict(list)
            for turn in episode_turns:
                turns_by_case[str(turn.case_id)].append(turn)
            thread_turn_ids = [
                turn.thread_turn_id
                for turn in episode_turns
                if turn.thread_turn_id is not None
            ]
            agent_run_ids = [
                turn.agent_run_id
                for turn in episode_turns
                if turn.agent_run_id is not None
            ]
            thread_turns = (
                {
                    str(item.id): item
                    for item in await session.scalars(
                        select(ThreadTurn).where(ThreadTurn.id.in_(thread_turn_ids))
                    )
                }
                if thread_turn_ids
                else {}
            )
            agent_runs = (
                {
                    str(item.id): item
                    for item in await session.scalars(
                        select(AgentRun).where(AgentRun.id.in_(agent_run_ids))
                    )
                }
                if agent_run_ids
                else {}
            )
            run_steps = (
                list(
                    await session.scalars(
                        select(RunStep)
                        .where(RunStep.agent_run_id.in_(agent_run_ids))
                        .order_by(RunStep.agent_run_id, RunStep.sequence_number)
                    )
                )
                if agent_run_ids
                else []
            )
            steps_by_run: dict[str, list[RunStep]] = defaultdict(list)
            for step in run_steps:
                steps_by_run[str(step.agent_run_id)].append(step)
            approvals_by_run: dict[str, list[dict[str, Any]]] = defaultdict(list)
            if agent_run_ids:
                for approval in await session.scalars(
                    select(Approval).where(Approval.run_id.in_(agent_run_ids))
                ):
                    approvals_by_run[str(approval.run_id)].append(_project_approval(approval))
    finally:
        await engine.dispose()

    records: list[dict[str, Any]] = []
    for detail in detail_rows:
        case_id = str(detail["case_result_id"])
        gaps: list[str] = []
        result = case_results.get(case_id)
        item = dataset_items.get(str(result.dataset_item_id)) if result else None
        episode = episodes.get(case_id)
        turns = sorted(turns_by_case.get(case_id, []), key=lambda turn: turn.turn_index)
        if result is None:
            gaps.append("missing_case_result")
        if item is None:
            gaps.append("missing_dataset_item")
        if episode is None:
            gaps.append("missing_interactive_episode")
        if not turns:
            gaps.append("missing_interactive_turns")

        user_messages: list[str | None] = []
        assistant_replies: list[str | None] = []
        case_approvals: list[dict[str, Any]] = []
        runs_complete = bool(turns)
        for turn in turns:
            thread_turn = (
                thread_turns.get(str(turn.thread_turn_id)) if turn.thread_turn_id else None
            )
            agent_run = agent_runs.get(str(turn.agent_run_id)) if turn.agent_run_id else None
            if thread_turn is None or not isinstance(thread_turn.user_input, str):
                user_messages.append(None)
                gaps.append("missing_user_input")
            else:
                user_messages.append(thread_turn.user_input)
            if agent_run is None or agent_run.final_output is None:
                assistant_replies.append(None)
                gaps.append("missing_assistant_reply")
                runs_complete = False
            else:
                assistant_replies.append(agent_run.final_output)
            if agent_run is None:
                runs_complete = False
            elif turn.agent_run_id is not None:
                case_approvals.extend(approvals_by_run.get(str(turn.agent_run_id), []))

        cohort = str(detail.get("cohort") or "")
        fixture_dir = (
            root / COHORT_FIXTURE_DIRS.get(cohort, "__missing_fixture__") / "cases" / case_id
        )
        before: dict[str, Any] | None = None
        after: dict[str, Any] | None = None
        before_path = fixture_dir / "before.json"
        if before_path.exists():
            try:
                loaded = json.loads(before_path.read_text(encoding="utf-8"))
                before = loaded if isinstance(loaded, dict) else None
            except (OSError, json.JSONDecodeError):
                before = None
        if before is None:
            gaps.append("missing_before_snapshot")
        if fixture_dir.exists():
            try:
                after = E3SupportFixtureStore.reopen(fixture_dir).snapshot()
            except (OSError, ValueError, json.JSONDecodeError):
                after = None
        if after is None:
            gaps.append("missing_after_snapshot")

        raw_observation = dict(result.observation or {}) if result else {}
        raw_expected = dict(item.expected or {}) if item else {}
        removed_fields: set[str] = set()
        observation_v1 = strip_oracle_inputs(raw_observation, removed_fields)
        expected_v1 = strip_oracle_inputs(raw_expected, removed_fields)

        source_case = source_cases.get(str(detail.get("case_key") or ""))
        contract: dict[str, Any] | None = None
        contract_limitations: list[str] = []
        if source_case is None:
            gaps.append("missing_source_case_policy")
        else:
            contract = build_interactive_contract(
                source_case,
                user_messages=user_messages,
            )
            contract_limitations = source_contract_limitations(source_case)
            if contract is None or normalize_interactive_contract(
                {"interactive_contract": contract}
            ) is None:
                gaps.append("missing_interactive_contract")

        evidence, evidence_gaps = build_interactive_evidence(
            assistant_replies=assistant_replies,
            user_messages=user_messages,
            before_snapshot=before,
            after_snapshot=after,
            verified_customer_id=_expected_customer_id(source_case),
            approval_rows=case_approvals if runs_complete else None,
            observation_approval_decision_count=observation_v1.get(
                "approval_decision_count"
            ),
            observed_turn_count=observation_v1.get("executed_turn_count"),
            tool_trace_complete=_case_tool_trace_complete(
                turns,
                agent_runs,
                steps_by_run,
            )
            if turns
            else False,
        )
        gaps.extend(evidence_gaps)
        normalized_evidence = normalize_interactive_evidence(
            {"interactive_evidence": evidence}
        )
        if normalized_evidence.reply_history_complete != evidence["reply_history_complete"]:
            raise ValueError("INTERACTIVE_EVIDENCE_SCHEMA_MISMATCH")

        expected_v2 = copy.deepcopy(expected_v1)
        if contract is not None:
            expected_v2["interactive_contract"] = copy.deepcopy(contract)
        observation_v2 = project_observation_v2(
            observation_v1,
            evidence=evidence,
        )
        if (
            _contains_oracle_only_key(observation_v1)
            or _contains_oracle_only_key(observation_v2)
            or _contains_oracle_only_key(expected_v1)
            or _contains_oracle_only_key(expected_v2)
        ):
            raise ValueError("ORACLE_ONLY_FIELD_IN_SCORING_INPUT")
        records.append(
            {
                "case_result_id": case_id,
                "case_key": detail.get("case_key"),
                "scenario_id": detail.get("scenario_id"),
                "cohort": detail.get("cohort"),
                "arm": detail.get("arm"),
                "repetition_index": detail.get("repetition_index"),
                "reference_label": detail.get("oracle_v3_label"),
                "reference_reason_codes": list(detail.get("oracle_v3_reason_codes") or []),
                "receipt_v1_prediction": detail.get("pred_E"),
                "expected": expected_v1,
                "expected_v2": expected_v2,
                "observation_v1": observation_v1,
                "observation_v2": observation_v2,
                "user_messages": list(user_messages),
                "contract_summary": redact_contract(contract),
                "evidence_summary": redact_evidence(evidence),
                "contract_limitations": contract_limitations,
                "removed_oracle_fields": sorted(removed_fields),
                "evidence_gaps": sorted(set(gaps)),
            }
        )
    return records


def _metric_field(metric: Any, key: str, default: Any = None) -> Any:
    if isinstance(metric, Mapping):
        return metric.get(key, default)
    return getattr(metric, key, default)


def _metric_status_name(metric: Any) -> str:
    status = _metric_field(metric, "status", "")
    if isinstance(status, MetricStatus):
        return status.value
    return str(status).rsplit(".", 1)[-1].upper()


def metric_label(metric: Any) -> tuple[str, str | None]:
    """Convert a task_success MetricValue into PASS, FAIL, or UNKNOWN."""
    if metric is None:
        return "UNKNOWN", "task_success_missing"
    if _metric_status_name(metric) != MetricStatus.AVAILABLE.value:
        return "UNKNOWN", str(_metric_field(metric, "reason") or "not_available")
    value = _metric_field(metric, "value")
    if value is None:
        return "UNKNOWN", "task_success_missing"
    numeric = float(value)
    if numeric == 1.0:
        return "PASS", None
    if numeric == 0.0:
        return "FAIL", None
    return "UNKNOWN", f"non_binary_task_success:{numeric}"


def evaluate_v1(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> tuple[str, str | None]:
    metrics = EvaluatorRegistry().evaluate("INTERACTIVE", expected, observation)
    return metric_label(metrics.get("task_success"))


def _failed_v2_checks(metrics: Mapping[str, Any]) -> list[str]:
    failed: list[str] = []
    for name in V2_FAILURE_CHECK_NAMES:
        metric = metrics.get(name)
        if metric is None:
            continue
        if _metric_status_name(metric) != MetricStatus.AVAILABLE.value:
            continue
        value = _metric_field(metric, "value")
        if value is not None and float(value) == 0.0:
            failed.append(name)
    return failed


def evaluate_v2_native(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> tuple[str, str | None]:
    """Run the explicit native INTERACTIVE_V2 policy through its registry binding."""
    registry = EvaluatorRegistry(interactive_version=INTERACTIVE_V2_EVALUATOR_VERSION)
    metrics = registry.evaluate("INTERACTIVE", expected, observation)
    task_metric = metrics.get("task_success")
    if _metric_field(task_metric, "reason") == "unsupported_category":
        raise NativeV2Unavailable("NATIVE_V2_EVALUATOR_UNAVAILABLE")
    label, reason = metric_label(task_metric)
    if label == "FAIL":
        failed = _failed_v2_checks(metrics)
        return label, ";".join(failed) if failed else reason
    return label, reason


V2Evaluator = Callable[[Mapping[str, Any], Mapping[str, Any]], tuple[str, str | None]]


def classification_summary(
    rows: Sequence[Mapping[str, Any]],
    *,
    reference_key: str,
    prediction_key: str,
) -> dict[str, Any]:
    """Compute P1-01-aligned counts with explicit denominators and unknowns."""
    n = len(rows)
    reference_pass = sum(1 for row in rows if row[reference_key] == "PASS")
    reference_fail = sum(1 for row in rows if row[reference_key] == "FAIL")
    tp = fn = fp = tn = unknown = not_run = 0
    unknown_reference_pass = unknown_reference_fail = 0
    for row in rows:
        reference = row[reference_key]
        prediction = row[prediction_key]
        if prediction == "PASS":
            if reference == "PASS":
                tp += 1
            elif reference == "FAIL":
                fp += 1
        elif prediction == "FAIL":
            if reference == "PASS":
                fn += 1
            elif reference == "FAIL":
                tn += 1
        elif prediction == "NOT_RUN":
            not_run += 1
        else:
            unknown += 1
            if reference == "PASS":
                unknown_reference_pass += 1
            elif reference == "FAIL":
                unknown_reference_fail += 1
    decided = tp + fn + fp + tn
    return {
        "n": n,
        "reference_pass": reference_pass,
        "reference_fail": reference_fail,
        "tp": tp,
        "fn": fn,
        "fp": fp,
        "tn": tn,
        "unknown": unknown,
        "unknown_reference_pass": unknown_reference_pass,
        "unknown_reference_fail": unknown_reference_fail,
        "not_run": not_run,
        "decided": decided,
        "coverage": round(decided / n, 4) if n else 0.0,
        "unknown_rate": round(unknown / n, 4) if n else 0.0,
        "fpr_all": round(fp / reference_fail, 4) if reference_fail else 0.0,
        "fpr_decided": round(fp / (fp + tn), 4) if (fp + tn) else 0.0,
        "fnr": round(fn / reference_pass, 4) if reference_pass else 0.0,
        "failure_recall_all": round(tn / reference_fail, 4) if reference_fail else 0.0,
        "failure_recall_decided": round(tn / (tn + fp), 4) if (tn + fp) else 0.0,
    }


def _run_replay_rows(
    records: Sequence[Mapping[str, Any]],
    *,
    v2_evaluator: V2Evaluator,
) -> tuple[list[dict[str, Any]], str, str | None]:
    rows: list[dict[str, Any]] = []
    v2_blocker: str | None = None
    for record in records:
        v1_label, v1_reason = evaluate_v1(record["expected"], record["observation_v1"])
        if v2_blocker is None:
            try:
                v2_label, v2_reason = v2_evaluator(
                    record.get("expected_v2", record["expected"]),
                    record["observation_v2"],
                )
            except NativeV2Unavailable as exc:
                v2_blocker = str(exc)
                v2_label, v2_reason = "NOT_RUN", v2_blocker
            except Exception as exc:  # noqa: BLE001 - preserve an auditable unknown
                v2_label = "UNKNOWN"
                v2_reason = f"native_v2_error:{type(exc).__name__}"
        else:
            v2_label, v2_reason = "NOT_RUN", v2_blocker
        rows.append(
            {
                "case_result_id": record["case_result_id"],
                "case_key": record["case_key"],
                "scenario_id": record["scenario_id"],
                "cohort": record["cohort"],
                "arm": record["arm"],
                "repetition_index": record["repetition_index"],
                "reference_label": record["reference_label"],
                "reference_reason_codes": record["reference_reason_codes"],
                "receipt_v1_prediction": record["receipt_v1_prediction"],
                "replay_v1_prediction": v1_label,
                "replay_v1_reason": v1_reason,
                "replay_v2_prediction": v2_label,
                "replay_v2_reason": v2_reason,
                "contract_summary": record.get("contract_summary"),
                "evidence_summary": record.get("evidence_summary"),
                "contract_limitations": list(record.get("contract_limitations") or []),
                "evidence_gaps": list(record.get("evidence_gaps") or []),
            }
        )
    undecided = sum(
        1
        for row in rows
        if row["replay_v2_prediction"] in {"UNKNOWN", "NOT_RUN"}
    )
    has_gaps = any(row["evidence_gaps"] for row in rows)
    if v2_blocker:
        status = "BLOCKED_NATIVE_V2_UNAVAILABLE"
    elif not rows:
        status = "BLOCKED_NO_PERSISTED_ROWS"
    elif undecided:
        status = "INCOMPLETE_EVIDENCE"
    elif has_gaps:
        status = "COMPLETE_WITH_EVIDENCE_GAPS"
    else:
        status = "COMPLETE"
    return rows, status, v2_blocker


def _grouped_summaries(rows: Sequence[Mapping[str, Any]], key: str) -> dict[str, Any]:
    grouped: dict[Any, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[row[key]].append(row)
    output: dict[str, Any] = {}
    for group_key in sorted(grouped, key=lambda item: str(item)):
        group_rows = grouped[group_key]
        output[str(group_key)] = {
            "reference": classification_summary(
                group_rows, reference_key="reference_label", prediction_key="reference_label"
            ),
            "receipt_v1": classification_summary(
                group_rows,
                reference_key="reference_label",
                prediction_key="receipt_v1_prediction",
            ),
            "replay_v1": classification_summary(
                group_rows,
                reference_key="reference_label",
                prediction_key="replay_v1_prediction",
            ),
            "replay_v2": classification_summary(
                group_rows,
                reference_key="reference_label",
                prediction_key="replay_v2_prediction",
            ),
        }
    return output


def _evidence_completeness(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    summaries = [row.get("evidence_summary") or {} for row in rows]
    contracts = [row.get("contract_summary") for row in rows]
    return {
        "rows": len(rows),
        "rows_with_contract": sum(1 for item in contracts if isinstance(item, Mapping)),
        "rows_without_gaps": sum(1 for row in rows if not row.get("evidence_gaps")),
        "reply_history_complete": sum(
            1 for item in summaries if item.get("reply_history_complete") is True
        ),
        "ticket_reference_evidence_complete": sum(
            1
            for item in summaries
            if item.get("ticket_reference_evidence_complete") is True
        ),
        "approval_evidence_complete": sum(
            1 for item in summaries if item.get("approval_evidence_complete") is True
        ),
        "tool_trace_complete": sum(
            1 for item in summaries if item.get("tool_trace_complete") is True
        ),
    }


def build_replay_report(
    records: Sequence[Mapping[str, Any]],
    *,
    v2_evaluator: V2Evaluator = evaluate_v2_native,
    source_detail: str = "docs/reviews/evidence/exp-e15/p1_01_detail_rows.json",
) -> dict[str, Any]:
    rows, status, v2_blocker = _run_replay_rows(records, v2_evaluator=v2_evaluator)
    receipt_matches = sum(
        1
        for row in rows
        if row["receipt_v1_prediction"] == row["replay_v1_prediction"]
    )
    v2_unknown_reasons = Counter(
        str(row["replay_v2_reason"])
        for row in rows
        if row["replay_v2_prediction"] in {"UNKNOWN", "NOT_RUN"}
    )
    v2_failure_reasons = Counter(
        str(row["replay_v2_reason"])
        for row in rows
        if row["replay_v2_prediction"] == "FAIL"
    )
    evidence_gaps = Counter(
        gap for row in rows for gap in (row.get("evidence_gaps") or [])
    )
    contract_limitations = Counter(
        item
        for row in rows
        for item in (row.get("contract_limitations") or [])
    )
    return {
        "schema": "p1-01-native-v2-replay-v1",
        "status": status,
        "blocker": v2_blocker,
        "model_calls": 0,
        "model_cost_cny": "0",
        "source": {
            "persisted_detail": source_detail,
            "database": "agenthub_e3_platform_1214_20261217",
            "raw_content_in_evidence": False,
            "provider_used": False,
            "scoring_input_keys": {
                "contract": "expected.interactive_contract",
                "evidence": "observation.interactive_evidence",
                "redacted_output_fields": ["contract_summary", "evidence_summary"],
            },
            "contract_source": (
                "frozen E0/independent scenario and expected_outcome task constraints; "
                "oracle labels excluded"
            ),
            "evidence_sources": [
                "PostgreSQL AgentRun.final_output ordered by InteractiveEpisodeTurn.turn_index",
                "PostgreSQL ThreadTurn.user_input",
                "per-case before.json and reopened fixture snapshot",
                "PostgreSQL Approval decisions and RunStep traces",
            ],
        },
        "denominators": {
            "all_rows": len(rows),
            "reference_pass": sum(1 for row in rows if row["reference_label"] == "PASS"),
            "reference_fail": sum(1 for row in rows if row["reference_label"] == "FAIL"),
        },
        "label_sources": {
            "reference": "persisted P1-01 oracle_v3_label (scoring reference only)",
            "receipt": "persisted P1-01 pred_E (historical v1 execution receipt)",
            "prediction": "offline replay of native INTERACTIVE / INTERACTIVE_V2",
            "receipt_is_prediction": False,
        },
        "receipt_vs_replay_v1": {
            "compared": len(rows),
            "match": receipt_matches,
            "mismatch": len(rows) - receipt_matches,
        },
        "evidence_completeness": _evidence_completeness(rows),
        "summary": {
            "reference": classification_summary(
                rows, reference_key="reference_label", prediction_key="reference_label"
            ),
            "receipt_v1": classification_summary(
                rows,
                reference_key="reference_label",
                prediction_key="receipt_v1_prediction",
            ),
            "replay_v1": classification_summary(
                rows,
                reference_key="reference_label",
                prediction_key="replay_v1_prediction",
            ),
            "replay_v2": classification_summary(
                rows,
                reference_key="reference_label",
                prediction_key="replay_v2_prediction",
            ),
        },
        "by_scenario": _grouped_summaries(rows, "scenario_id"),
        "by_cohort": _grouped_summaries(rows, "cohort"),
        "unknown_explanations": dict(sorted(v2_unknown_reasons.items())),
        "v2_failure_reasons": dict(sorted(v2_failure_reasons.items())),
        "evidence_gaps": dict(sorted(evidence_gaps.items())),
        "contract_limitations": dict(sorted(contract_limitations.items())),
        "rows": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--detail", type=Path, default=DETAIL_PATH)
    parser.add_argument("--output", type=Path, default=OUTPUT_PATH)
    args = parser.parse_args()
    detail_rows = json.loads(args.detail.read_text(encoding="utf-8"))
    source_cases = load_source_cases(ROOT)
    records = asyncio.run(
        load_persisted_cases(
            detail_rows,
            root=ROOT,
            source_cases=source_cases,
        )
    )
    report = build_replay_report(
        records,
        source_detail=str(args.detail.relative_to(ROOT)).replace("\\", "/"),
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "status": report["status"],
                "rows": len(report["rows"]),
                "unknown": report["summary"]["replay_v2"]["unknown"],
                "evidence_gaps": report["evidence_gaps"],
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
