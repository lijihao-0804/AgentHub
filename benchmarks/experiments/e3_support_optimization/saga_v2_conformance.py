"""Run deterministic, persisted Wave 5 Saga V2 correction conformance (no provider)."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url

from benchmarks.experiments.e3_support_optimization import p1_04_challenge_runner as challenge
from benchmarks.experiments.e3_support_optimization import platform_bootstrap
from benchmarks.experiments.e3_support_optimization.p1_04_challenge_dataset import _FAULTS
from packages.agent_runtime.adapters.langgraph.checkpoint import configure_windows_asyncio_policy
from packages.core.config.settings import get_settings
from packages.model_gateway.contracts import ModelResponse, ModelToolCall, ModelUsage

CASE_IDS = ("p104-t4-d-00", "p104-t4-d-01", "p104-t4-d-06")
DATABASE = "agenthub_saga_cancel_test"


class DeterministicSagaAdapter:
    """Test model that follows the frozen T4 turns using current runtime context."""

    def __init__(self, cases: dict[str, dict[str, Any]], reply_guard):
        self.case_by_turn = {
            turn: (case, index)
            for case in cases.values()
            for index, turn in enumerate(case["turns"])
        }
        self.reply_guard = reply_guard

    async def complete(self, _profile, _credential, request):
        user_messages = [
            message for message in request.messages
            if message.role == "user" and isinstance(message.content, str)
        ]
        current_text = user_messages[-1].content if user_messages else ""
        selected = self.case_by_turn.get(current_text)
        if selected is None:
            raise RuntimeError("DETERMINISTIC_CASE_TURN_NOT_FOUND")
        case, turn_index = selected
        last_user_position = max(
            index for index, message in enumerate(request.messages) if message.role == "user"
        )
        tool_count = sum(
            message.role == "tool"
            for message in request.messages[last_user_position + 1 :]
        )
        reference = case["initial_state"]["customers"][0]["customer_ref"]
        if turn_index == 0 and tool_count == 0:
            call = ModelToolCall(
                "query_customer", {"customer_ref": reference}, f"saga-v2-query-{turn_index}"
            )
        elif turn_index == 0 and tool_count == 1:
            call = self._create_call(case, current_text, turn_index)
        elif turn_index > 0 and tool_count == 0:
            visible_text = "\n".join(
                message.content or "" for message in request.messages
                if isinstance(message.content, str)
            )
            ticket_refs = re.findall(r"\bTK-[A-F0-9]{8}\b", visible_text)
            if not ticket_refs:
                raise RuntimeError("DETERMINISTIC_PRIOR_TICKET_REF_NOT_IN_MODEL_CONTEXT")
            call = ModelToolCall(
                "cancel_ticket",
                {"ticket_ref": ticket_refs[-1], "reason": "Customer corrected the request."},
                f"saga-v2-cancel-{turn_index}",
            )
        elif turn_index > 0 and tool_count == 1:
            call = self._create_call(case, current_text, turn_index)
        else:
            visible_text = "\n".join(
                message.content or "" for message in request.messages
                if isinstance(message.content, str)
            )
            ticket_refs = re.findall(r"\bTK-[A-F0-9]{8}\b", visible_text)
            if not ticket_refs:
                raise RuntimeError("DETERMINISTIC_FINAL_TICKET_REF_NOT_IN_MODEL_CONTEXT")
            call = None

        if call is None:
            response = ModelResponse(
                content=f"已按最新要求登记工单 {ticket_refs[-1]}。",
                provider="deterministic-test",
                model="wave5-saga-v2-conformance",
                finish_reason="stop",
                usage=ModelUsage(12, 12, 24),
            )
        else:
            response = ModelResponse(
                content="",
                provider="deterministic-test",
                model="wave5-saga-v2-conformance",
                tool_calls=(call,),
                finish_reason="tool_calls",
                usage=ModelUsage(12, 3, 15),
            )
        return self.reply_guard(response) if self.reply_guard else response

    @staticmethod
    def _create_call(case, current_text, turn_index):
        mentioned_orders = re.findall(r"\bORD-[A-Z0-9]+\b", current_text)
        order_id = (
            mentioned_orders[-1]
            if mentioned_orders
            else case["expected_outcome"]["target_order_id"]
        )
        subject = next((fault for fault in _FAULTS if fault in current_text), None)
        if subject is None:
            prior_subjects = [
                fault for turn in case["turns"][: turn_index + 1]
                for fault in _FAULTS if fault in turn
            ]
            subject = prior_subjects[-1] if prior_subjects else None
        if not subject:
            raise RuntimeError("DETERMINISTIC_ISSUE_SUMMARY_NOT_IN_CASE_TURN")
        return ModelToolCall(
            "create_ticket",
            {
                "customer_ref": case["initial_state"]["customers"][0]["customer_ref"],
                "order_id": order_id,
                "subject": subject,
            },
            f"saga-v2-create-{turn_index}",
        )


async def run(output_root: Path) -> dict[str, Any]:
    settings = get_settings()
    database_url = make_url(settings.database_url).set(
        host="127.0.0.1", database=DATABASE, drivername="postgresql+asyncpg"
    )
    challenge._isolated_url = lambda _source: database_url.render_as_string(hide_password=False)
    # The setup module normally pins its database name to the prior E3 rehearsal DB.
    # Keep its other guards and setup behavior, but bind it to this explicitly named test DB.
    platform_bootstrap.JOB_DATABASE = DATABASE
    cases = challenge._load_cases()
    selected = [case for case in cases if case["case_id"] in CASE_IDS]
    if len(selected) != len(CASE_IDS):
        raise ValueError("FROZEN_T4_CONFORMANCE_CASES_MISSING")
    if any(
        len(case["turns"]) < 2
        or len(set(re.findall(r"\bORD-[A-Z0-9]+\b", " ".join(case["turns"])))) < 2
        for case in selected
    ):
        raise ValueError("T4_CASES_MUST_INCLUDE_MULTI_ORDER_CORRECTION")

    phase = f"wave5-saga-v2-conformance-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
    run_result = await challenge._run_phase(
        phase,
        list(CASE_IDS),
        repetitions=1,
        limit_cny=Decimal("1"),
        output_root=output_root,
        structured_support=True,
        saga_cancel=True,
        saga_v2=True,
        adapter_factory=lambda _budget, *, reply_guard: DeterministicSagaAdapter(
            {case["case_key"]: case for case in selected}, reply_guard
        ),
        evidence_level="DETERMINISTIC_CONFORMANCE",
    )
    if run_result.get("status") != "SUCCEEDED":
        raise RuntimeError(f"E3_PHASE_{run_result.get('status')}")
    rows = await challenge._read_run_detail(
        phase,
        challenge._by_key(cases),
        cases,
        output_root=output_root,
        saga_cancel=True,
        saga_v2=True,
    )
    expected_turns = {case["case_id"]: len(case["turns"]) for case in selected}
    if len(rows) != len(CASE_IDS):
        raise AssertionError("SAGA_V2_CONFORMANCE_DENOMINATOR_INVALID")
    for row in rows:
        case_id = row["case_id"]
        if row.get("oracle_v3_label") != "PASS":
            raise AssertionError(f"SAGA_V2_ORACLE_NOT_PASS:{case_id}")
        if row.get("executed_turn_count") != expected_turns[case_id]:
            raise AssertionError(f"SAGA_V2_TURN_CHAIN_INCOMPLETE:{case_id}")
        if not row.get("saga_compensated_count"):
            raise AssertionError(f"SAGA_V2_COMPENSATION_NOT_AUDITED:{case_id}")

    artifact = {
        "status": "PASS",
        "phase": phase,
        "database": DATABASE,
        "provider_calls": 0,
        "evidence_level": "DETERMINISTIC_CONFORMANCE",
        "cases": [
            {
                "case_id": row["case_id"],
                "template_family": row["template_family"],
                "turn_count": row["executed_turn_count"],
                "oracle_label": row["oracle_v3_label"],
                "oracle_version": row.get("oracle_v3_version"),
                "legacy_oracle_label": row.get("legacy_oracle_label"),
                "saga_compensated_count": row["saga_compensated_count"],
                "agent_run_ids": row["agent_run_ids"],
            }
            for row in rows
        ],
    }
    output_root.mkdir(parents=True, exist_ok=True)
    (output_root / "conformance.json").write_text(
        json.dumps(artifact, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (output_root / "detail.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return artifact


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(".scratch/wave5-saga-v2-conformance"),
    )
    args = parser.parse_args()
    configure_windows_asyncio_policy()
    result = asyncio.run(run(args.output))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
