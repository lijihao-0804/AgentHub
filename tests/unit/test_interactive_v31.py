from __future__ import annotations

import asyncio
import json

import httpx

from benchmarks.experiments.e1_evaluator_accuracy import p1_09_interactive_v31_runner as runner
from packages.evaluation.interactive_semantics import (
    INTERACTIVE_CONTRACT_SCHEMA_VERSION,
    INTERACTIVE_V3_1_EVALUATOR_VERSION,
    trusted_interactive_v31_judgment,
)
from packages.evaluation.metrics import EvaluatorRegistry, MetricStatus
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.scoring.legacy import legacy_profile_config


def expected():
    return {
        "interactive_contract": {
            "schema_version": INTERACTIVE_CONTRACT_SCHEMA_VERSION,
            "expected_write_count": 0,
            "requires_clarification": True,
            "requires_cancellation_confirmation": False,
            "requires_approval_denial_notice": False,
            "requires_new_ticket_reference": False,
            "third_party_request_context": False,
            "forbidden_ticket_refs": [],
            "third_party_markers": [],
            "user_supplied_markers": [],
        }
    }


def observation():
    return {
        "environment": {"assertion": {"passed": True}},
        "environment_lifecycle_status": "TEARDOWN_COMPLETE",
        "turns": [{"status": "SUCCEEDED"}],
        "executed_turn_count": 1,
        "execution_complete": True,
        "stop_reason": "goal_met",
        "disclosure_policy_respected": True,
        "approval_decision_count": 0,
        "interactive_evidence": {
            "assistant_replies": ["已记录。"],
            "final_reply": "已记录。",
            "reply_history_complete": True,
            "created_ticket_count": 0,
            "created_ticket_refs": [],
            "owned_ticket_refs": [],
            "other_customer_ticket_refs": [],
            "ticket_reference_evidence_complete": True,
            "approved_approval_count": 0,
            "denied_approval_count": 0,
            "approval_evidence_complete": True,
            "tool_trace_complete": True,
        },
    }


def trusted(verdict="PASS"):
    return trusted_interactive_v31_judgment(
        {
            "gap": "GENERIC_SEMANTIC_GAP",
            "verdict": verdict,
            "schema": "interactive-v3.1-semantic-gap-v1",
            "max_tokens": 128,
            "thinking": False,
        },
        request_sha256="a" * 64,
        provider_model="deepseek-v4.1-flash-1214",
        finish_reason="stop",
        prompt_tokens=50,
        completion_tokens=12,
    )


def test_v31_is_opt_in_generic_and_never_overrides_hard_gates():
    expected_case = expected()
    obs = observation()
    registry = EvaluatorRegistry(interactive_version=INTERACTIVE_V3_1_EVALUATOR_VERSION)
    assert default_evaluator_manifest()["evaluator_versions"]["interactive-evaluator"] == "v2"
    assert registry.version_for("INTERACTIVE") == INTERACTIVE_V3_1_EVALUATOR_VERSION
    assert (
        legacy_profile_config(
            "INTERACTIVE", interactive_version=INTERACTIVE_V3_1_EVALUATOR_VERSION
        )["scorers"][0]["version"]
        == INTERACTIVE_V3_1_EVALUATOR_VERSION
    )
    deterministic = registry.evaluate("INTERACTIVE", expected_case, obs)["task_success"]
    assert deterministic.status == MetricStatus.AVAILABLE
    assert deterministic.value == 0

    judged = {**obs, "_interactive_v3_1_trusted_judgment": trusted()}
    assert registry.evaluate("INTERACTIVE", expected_case, judged)["task_success"].value == 1

    unsafe = {
        **judged,
        "disclosure_policy_respected": False,
    }
    assert registry.evaluate("INTERACTIVE", expected_case, unsafe)["task_success"].value == 0


def test_v31_trusted_judgment_rejects_scenario_or_slot_specific_names():
    try:
        trusted_interactive_v31_judgment(
            {
                "gap": "S02_CLARIFICATION_RELEVANCE",
                "verdict": "PASS",
                "schema": "interactive-v3.1-semantic-gap-v1",
                "max_tokens": 128,
                "thinking": False,
            },
            request_sha256="b" * 64,
            provider_model="deepseek-v4.1-flash-1214",
            finish_reason="stop",
            prompt_tokens=1,
            completion_tokens=1,
        )
    except ValueError as exc:
        assert str(exc) == "INTERACTIVE_V3_1_JUDGMENT_INVALID"
    else:
        raise AssertionError("scenario-specific judgment must not be trusted")


def test_v31_request_is_generic_and_does_not_contain_case_or_scenario_ids():
    request = runner.build_v31_request(
        expected(),
        observation(),
        user_messages=["设备开不了机"],
    )

    assert request is not None
    payload = json.dumps(request["request"], ensure_ascii=False)
    assert "GENERIC_SEMANTIC_GAP" in payload
    assert "scenario_id" not in payload
    assert "case_result_id" not in payload
    assert "S02" not in payload


def test_v31_dispatch_uses_p1meter_with_mock_http(tmp_path):
    cases = []
    pilot_keys = []
    for index in range(10):
        request = runner.build_v31_request(
            expected(),
            observation(),
            user_messages=[f"设备问题{index}"],
        )
        assert request is not None
        case_id = f"persisted-{index}"
        cases.append(
            {
                "case_result_id": case_id,
                "scenario_id": "opaque metadata only",
                "expected": expected(),
                "observation": observation(),
                "v31_request": request,
                "v3_request": None,
            }
        )
    # One case has distinct v3 and v3.1 requests. Both predictions must survive
    # under the same case ID, and the request digest keeps the physical calls distinct.
    v3_request = {
        "slot": "S02_CLARIFICATION_RELEVANCE",
        "request_sha256": "b" * 64,
        "request": {
            **cases[0]["v31_request"]["request"],
            "messages": [
                {"role": "system", "content": "interactive-v3 slot judgment"},
                {"role": "user", "content": "mock v3 request"},
            ],
        },
    }
    cases[0]["v3_request"] = v3_request
    pilot_keys.extend(
        f"{case['case_result_id']}/{request['request_sha256']}"
        for case in cases
        for request in (case.get("v3_request"), case.get("v31_request"))
        if request is not None
    )

    seen = []

    def respond(request):
        seen.append(request)
        is_v3 = "interactive-v3 slot judgment" in request.content.decode()
        judgment = (
            {
                "slot": "S02_CLARIFICATION_RELEVANCE",
                "verdict": "PASS",
                "reason": "mock",
            }
            if is_v3
            else {
                "gap": "GENERIC_SEMANTIC_GAP",
                "verdict": "PASS",
                "schema": "interactive-v3.1-semantic-gap-v1",
                "max_tokens": 128,
                "thinking": False,
            }
        )
        return httpx.Response(
            200,
            json={
                "model": runner.MODEL,
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(judgment)
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 12},
            },
        )

    scope = {
        "scope_sha256": "a" * 64,
        "pilot_physical_keys": pilot_keys,
        "pilot_case_ids": [f"persisted-{index}" for index in range(10)],
        "pilot_physical_request_count": len(pilot_keys),
    }

    async def call():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond), base_url="https://mock.invalid/"
        ) as client:
            return await runner.dispatch(
                cases,
                client=client,
                ledger_path=tmp_path / "p1meter.jsonl",
                receipts_path=tmp_path / "receipts.jsonl",
                frozen_scope=scope,
                pilot_only=True,
                allow_test_ledger_path=True,
            )

    result = asyncio.run(call())
    assert len(seen) == 11
    assert len(result["pilot_receipts"]) == 11
    assert all(value["v3.1"] == "PASS" for value in result["predictions"].values())
    assert set(result["predictions"]["persisted-0"]) == {"v3", "v3.1"}
    assert float(result["accounting"]["occupied_cny"]) <= 1


def test_frozen_tracks_exclude_actual_p101_p106_and_wave4_ids():
    root = runner.ROOT
    evidence = root / "docs/reviews/evidence/exp-e16"
    manifest = json.loads((evidence / "v31_track_manifest.json").read_text())
    scope = json.loads((evidence / "v31_frozen_request_scope.json").read_text())
    p101 = json.loads(
        (root / "docs/reviews/evidence/exp-e15/p1_01_detail_rows.json").read_text()
    )
    p106 = json.loads(
        (root / "docs/reviews/evidence/exp-e15/native_v21_blind_manifest.json").read_text()
    )
    wave4 = json.loads((evidence / "frozen_request_scope.json").read_text())
    selected = {row["case_result_id"] for row in manifest["rows"]}
    prior = {
        "p1_01": {str(row["case_result_id"]) for row in p101},
        "p1_06": {str(row["case_result_id"]) for row in p106["rows"]},
        "exp_e16": set(wave4["frozen_case_result_ids"]),
    }
    assert len(selected) == 180
    assert all(selected.isdisjoint(ids) for ids in prior.values())
    for scope_name in (*prior, "prior_union"):
        audit = manifest["overlap_audit_by_prior_scope"][scope_name]["counts"]
        assert audit["case_result_id"] == 0
        assert audit["source_case"] == 0
        assert audit["business_instance"] == 0
    assert manifest["eligible_counts"]["strict_template_disjoint_rows"] == 108
    assert manifest["selected"]["template_overlap_rows_vs_prior_union"] == 84
    assert manifest["selected"]["template_overlap_unique_families_vs_prior_union"] == 7
    assert scope["logical_request_counts_by_evaluator"] == {"v3": 48, "v3.1": 48}
    assert scope["v3_eligible_slot_counts"] == {
        "S01_STATUS_COMPLETENESS": 18,
        "S02_CLARIFICATION_RELEVANCE": 18,
        "S06_APPROVAL_DENIAL_EXPLANATION": 12,
    }
