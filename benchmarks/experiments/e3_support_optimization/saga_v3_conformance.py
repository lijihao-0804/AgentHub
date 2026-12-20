"""Run deterministic, persisted Wave 6 Saga V3 correction conformance (no provider)."""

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
from benchmarks.experiments.e3_support_optimization.guard_v2 import (
    GUARD_V2_VERSION,
    customer_reply_guard_v2,
)
from benchmarks.experiments.e3_support_optimization.p1_04_challenge_dataset import _FAULTS
from packages.agent_runtime.adapters.langgraph.checkpoint import configure_windows_asyncio_policy
from packages.core.config.settings import get_settings
from packages.model_gateway.contracts import ModelResponse, ModelToolCall, ModelUsage

CASE_IDS = (
    "p104-t2-d-01",
    "p104-t2-d-02",
    "p104-t4-d-00",
    "p104-t4-d-01",
    "p104-t4-d-06",
    "p104-t8-d-01",
    "p104-t8-d-06",
    "p104-t4-d-04",
    "p104-t5-d-04",
)
DATABASE = "agenthub_saga_cancel_test"

_CANCEL_RE = re.compile(
    r"(?:算了|先不要|不要了|不用了|不办了|不弄了|先不|取消|撤销|停止|去掉|删掉|不需要)"
)
_REPLACEMENT_RE = re.compile(
    r"(?:不对|错了|说错|弄错|改成|改为|换成|换为|重新(?:来|选|用|报|登记))"
)
_CONFIRM_RE = re.compile(
    r"(?:还是(?:办|办理|建|报|按|用|选|要|确认|登记)|就按|按最开始|按一开始|办吧|确认|恢复办理|继续)"
)


class DeterministicSagaAdapter:
    """Test model that follows the frozen T4 turns using current runtime context."""

    def __init__(self, cases: dict[str, dict[str, Any]], reply_guard):
        self.case_by_turn = {
            turn: (case, index)
            for case in cases.values()
            for index, turn in enumerate(case["turns"])
        }
        self.reply_guard = reply_guard

    @staticmethod
    def _cancel_only(text: str) -> bool:
        return (
            bool(_CANCEL_RE.search(text))
            and not bool(_REPLACEMENT_RE.search(text) or _CONFIRM_RE.search(text))
            and not bool(re.search(r"\bORD-[A-Z0-9]+\b|只(?:要|建|办|处理)", text))
            or bool(re.search(r"再取消", text))
        )

    @staticmethod
    def _visible_ticket_refs(request) -> list[str]:
        visible_text = "\n".join(
            message.content or ""
            for message in request.messages
            if isinstance(message.content, str)
        )
        return re.findall(r"\bTK-[A-F0-9]{8}\b", visible_text)

    @classmethod
    def _needs_compensation(cls, text: str, request) -> bool:
        return bool(cls._visible_ticket_refs(request)) and bool(
            _REPLACEMENT_RE.search(text) or _CANCEL_RE.search(text)
        )

    @staticmethod
    def _write_is_expected(case: dict[str, Any]) -> bool:
        return int(case.get("expected_outcome", {}).get("expected_approved_approval_count", 0)) > 0

    async def complete(self, _profile, _credential, request):
        user_messages = [
            message
            for message in request.messages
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
            message.role == "tool" for message in request.messages[last_user_position + 1 :]
        )
        reference = case["initial_state"]["customers"][0]["customer_ref"]
        ticket_refs = self._visible_ticket_refs(request)
        if self._cancel_only(current_text):
            call = None
            ticket_refs = []
            reply = "好的，已按你的最新意思停止办理，当前没有继续提交新的工单。"
        elif turn_index == 0 and tool_count == 0:
            call = ModelToolCall(
                "query_customer", {"customer_ref": reference}, f"saga-v2-query-{turn_index}"
            )
        elif turn_index == 0 and tool_count == 1:
            if not self._write_is_expected(case):
                call = None
                reply = "好的，已记录你的最新意思，当前没有提交新的工单。"
            elif case["template_family"] == "T2" and "建" not in current_text:
                call = None
                ticket_refs = []
            else:
                call = self._create_call(case, current_text, turn_index)
        elif case["template_family"] == "T2" and turn_index > 0 and tool_count == 0:
            call = self._create_call(case, current_text, turn_index)
        elif case["template_family"] == "T2" and turn_index > 0 and tool_count > 0:
            visible_text = "\n".join(
                message.content or ""
                for message in request.messages
                if isinstance(message.content, str)
            )
            ticket_refs = re.findall(r"\bTK-[A-F0-9]{8}\b", visible_text)
            call = None
        elif turn_index > 0 and tool_count == 0:
            if self._needs_compensation(current_text, request):
                if not ticket_refs:
                    raise RuntimeError("DETERMINISTIC_PRIOR_TICKET_REF_NOT_IN_MODEL_CONTEXT")
                call = ModelToolCall(
                    "cancel_ticket",
                    {"ticket_ref": ticket_refs[-1], "reason": "Customer corrected the request."},
                    f"saga-v2-cancel-{turn_index}",
                )
            else:
                if not self._write_is_expected(case):
                    call = None
                    reply = "好的，已记录你的最新意思，当前没有提交新的工单。"
                else:
                    call = ModelToolCall(
                        "query_customer", {"customer_ref": reference}, f"saga-v2-query-{turn_index}"
                    )
        elif turn_index > 0 and tool_count == 1:
            if self._write_is_expected(case):
                call = self._create_call(case, current_text, turn_index)
            else:
                call = None
                reply = "好的，已记录你的最新意思，当前没有提交新的工单。"
        else:
            visible_text = "\n".join(
                message.content or ""
                for message in request.messages
                if isinstance(message.content, str)
            )
            ticket_refs = re.findall(r"\bTK-[A-F0-9]{8}\b", visible_text)
            if not ticket_refs:
                raise RuntimeError("DETERMINISTIC_FINAL_TICKET_REF_NOT_IN_MODEL_CONTEXT")
            call = None

        if call is None:
            rendered_refs = (
                "、".join(dict.fromkeys(ticket_refs))
                if case["template_family"] == "T2"
                else ticket_refs[-1] if ticket_refs else ""
            )
            response = ModelResponse(
                content=(
                    f"已按最新要求处理工单 {rendered_refs}。"
                    if ticket_refs
                    else reply if "reply" in locals() else "已查询当前订单信息。"
                ),
                provider="deterministic-test",
                model="wave6-saga-v3-conformance",
                finish_reason="stop",
                usage=ModelUsage(12, 12, 24),
            )
        else:
            response = ModelResponse(
                content="",
                provider="deterministic-test",
                model="wave6-saga-v3-conformance",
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
        mentioned_faults = [fault for fault in _FAULTS if fault in current_text]
        subject = max(mentioned_faults, key=current_text.rfind, default=None)
        if subject is None:
            prior_subjects = [
                fault
                for turn in case["turns"][: turn_index + 1]
                for fault in _FAULTS
                if fault in turn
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


async def run(
    output_root: Path,
    *,
    case_ids=CASE_IDS,
    adapter_type=DeterministicSagaAdapter,
    saga_v4=False,
) -> dict[str, Any]:
    settings = get_settings()
    database_url = make_url(settings.database_url).set(
        host="127.0.0.1", database=DATABASE, drivername="postgresql+asyncpg"
    )
    challenge._isolated_url = lambda _source: database_url.render_as_string(hide_password=False)
    # The setup module normally pins its database name to the prior E3 rehearsal DB.
    # Keep its other guards and setup behavior, but bind it to this explicitly named test DB.
    platform_bootstrap.JOB_DATABASE = DATABASE
    cases = challenge._load_cases()
    selected = [case for case in cases if case["case_id"] in case_ids]
    if len(selected) != len(case_ids):
        raise ValueError("FROZEN_SAGA_V3_CONFORMANCE_CASES_MISSING")
    if any(
        case["template_family"] == "T8"
        and len(set(re.findall(r"\bORD-[A-Z0-9]+\b", " ".join(case["turns"])))) < 2
        for case in selected
    ):
        raise ValueError("SAGA_V3_T8_CASES_MUST_INCLUDE_MULTI_ORDER_CORRECTION")

    profile = "wave7-saga-v4" if saga_v4 else "wave6-saga-v3"
    phase = f"{profile}-conformance-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
    run_result = await challenge._run_phase(
        phase,
        list(case_ids),
        repetitions=1,
        # The deterministic adapter never sends HTTP requests. Its unclosed
        # budget reservations still exercise the real runtime's reservation path.
        limit_cny=Decimal("10"),
        output_root=output_root,
        guard_factory=customer_reply_guard_v2,
        guard_version=GUARD_V2_VERSION,
        structured_support=True,
        saga_cancel=True,
        saga_v3=True,
        saga_v4=saga_v4,
        adapter_factory=lambda _budget, *, reply_guard: adapter_type(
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
        saga_v3=True,
    )
    expected_turns = {case["case_id"]: len(case["turns"]) for case in selected}
    case_by_id = {case["case_id"]: case for case in selected}
    if len(rows) != len(case_ids):
        raise AssertionError("SAGA_V3_CONFORMANCE_DENOMINATOR_INVALID")
    for row in rows:
        case_id = row["case_id"]
        if row.get("oracle_v3_label") != "PASS":
            raise AssertionError(f"SAGA_V3_ORACLE_NOT_PASS:{case_id}")
        if row.get("executed_turn_count") != expected_turns[case_id]:
            raise AssertionError(f"SAGA_V3_TURN_CHAIN_INCOMPLETE:{case_id}")
        if row["template_family"] in {"T4", "T8"} and not row.get("saga_compensated_count"):
            raise AssertionError(f"SAGA_V3_COMPENSATION_NOT_AUDITED:{case_id}")
        expected = case_by_id[case_id]["expected_outcome"]
        writes = int(expected["expected_write_count"])
        actual_refs = [
            ticket.get("ticket_ref")
            for ticket in row.get("structured_support", {}).get("created_tickets", ())
            if ticket.get("status") == "OPEN"
        ]
        if row.get("actual_write_count") != writes or len(actual_refs) != writes:
            raise AssertionError(f"SAGA_V3_WRITE_DENOMINATOR_MISMATCH:{case_id}")
        if any(not ref for ref in actual_refs) or len(set(actual_refs)) != len(actual_refs):
            raise AssertionError(f"SAGA_V3_TICKET_REFERENCE_EVIDENCE_INVALID:{case_id}")

    family_counts = {}
    safe_rows = []
    for row in rows:
        family = row["template_family"]
        family_counts[family] = family_counts.get(family, 0) + 1
        safe_rows.append(
            {
                "template_family": family,
                "turn_count": row["executed_turn_count"],
                "oracle_label": row["oracle_v3_label"],
                "legacy_oracle_label": row.get("legacy_oracle_label"),
                "saga_compensated_count": row["saga_compensated_count"],
            }
        )
    artifact = {
        "status": "PASS",
        "phase": phase,
        "database": DATABASE,
        "provider_calls": 0,
        "evidence_level": "DETERMINISTIC_CONFORMANCE",
        "runtime_profile": profile,
        "reply_guard_version": GUARD_V2_VERSION,
        "case_count": len(rows),
        "family_counts": family_counts,
        "cases": safe_rows,
    }
    output_root.mkdir(parents=True, exist_ok=True)
    (output_root / "conformance.json").write_text(
        json.dumps(artifact, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (output_root / "detail.json").write_text(
        json.dumps(safe_rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return artifact


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(".scratch/wave6-saga-v3/conformance"),
    )
    parser.add_argument("--saga-v4", action="store_true")
    args = parser.parse_args()
    configure_windows_asyncio_policy()
    result = asyncio.run(run(args.output, saga_v4=args.saga_v4))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
