import pytest

from benchmarks.experiments.e3_support_optimization.trajectory_report import (
    _assemble_trials,
    _isolated_url,
    summarize_evidence,
    validate_report_scope,
)


def test_metrics_without_gold_annotations_are_explicitly_unavailable():
    report = summarize_evidence([])

    assert report["planned_metrics"]["tool_selection_f1"]["status"] == "NOT_AVAILABLE"
    assert report["planned_metrics"]["argument_accuracy"]["status"] == "NOT_AVAILABLE"
    assert report["planned_metrics"]["redundant_call_rate"]["status"] == "NOT_AVAILABLE"
    assert report["observed"]["proposed_tool_calls"]["count"] == 0
    assert report["observed"]["argument_validation_error_steps"]["rate"] is None


def test_observed_counters_use_proposals_executions_and_run_local_exact_signatures():
    trials = [
        {
            "runs": [
                {
                    "turn_ids": ["turn-1", "turn-2"],
                    "steps": [
                        {
                            "kind": "TOOL_PROPOSAL",
                            "safe_metadata": {
                                "tool_identities": ["query_customer", "query_customer"],
                                "arguments_hashes": ["same-hash", "same-hash"],
                            },
                        },
                        {
                            "kind": "TOOL_EXECUTE",
                            "status": "FAILED",
                            "safe_metadata": {
                                "error_code": "TOOL_ARGUMENT_INVALID",
                            },
                        },
                        {
                            "kind": "TOOL_EXECUTE",
                            "status": "SUCCEEDED",
                            "safe_metadata": {
                                "status": "SUCCEEDED",
                            },
                        },
                    ],
                }
            ]
        }
    ]

    report = summarize_evidence(trials)
    observed = report["observed"]

    assert report["run_count"] == 1 and report["turn_count"] == 2
    assert observed["proposed_tool_calls"] == {
        "count": 2,
        "denominator": "TOOL_PROPOSAL tool identities",
    }
    assert observed["proposal_argument_hash_coverage"] == {
        "count": 2,
        "denominator": 2,
        "rate": 1.0,
    }
    assert observed["argument_validation_error_steps"]["count"] == 1
    assert observed["argument_validation_error_steps"]["denominator"] == 2
    assert observed["repeated_exact_proposal_signatures"]["count"] == 1
    assert observed["repeated_exact_proposal_signatures"]["rate"] == 0.5
    assert report["planned_metrics"]["redundant_call_rate"]["value"] is None


def test_nested_call_results_surface_scenario_refusals_under_successful_batch_steps():
    report = summarize_evidence(
        [
            {
                "runs": [
                    {
                        "steps": [
                            {
                                "kind": "TOOL_EXECUTE",
                                "status": "SUCCEEDED",
                                "safe_metadata": {
                                    "tool_results": [
                                        {
                                            "tool_identity": "create_ticket",
                                            "status": "FAILED",
                                            "error_code": "TOOL_ARGUMENT_INVALID",
                                        },
                                        {
                                            "tool_identity": "query_customer",
                                            "status": "SUCCEEDED",
                                            "error_code": None,
                                        },
                                    ]
                                },
                            },
                            {
                                "kind": "ACTION",
                                "status": "SUCCEEDED",
                                "safe_metadata": {
                                    "action_results": [
                                        {
                                            "status": "UNKNOWN_OUTCOME",
                                            "error_code": "ACTION_TIMEOUT",
                                        }
                                    ]
                                },
                            },
                        ]
                    }
                ]
            }
        ]
    )

    observed = report["observed"]
    assert observed["tool_execution_steps"]["count"] == 1
    tool_results = observed["per_call_result_counts"]["tool"]
    assert tool_results["count"] == 2
    assert tool_results["denominator_count"] == 2
    assert tool_results["denominator"] == "persisted safe_metadata.tool_results rows"
    assert tool_results["status_counts"] == {"FAILED": 1, "SUCCEEDED": 1}
    assert tool_results["error_code_counts"] == {"TOOL_ARGUMENT_INVALID": 1}
    assert tool_results["argument_validation_error_calls"] == 1
    assert tool_results["argument_validation_error_rate"] == 0.5
    action_results = observed["per_call_result_counts"]["action"]
    assert action_results["count"] == 1
    assert action_results["denominator_count"] == 1
    assert action_results["status_counts"] == {"UNKNOWN_OUTCOME": 1}
    assert action_results["error_code_counts"] == {"ACTION_TIMEOUT": 1}


def test_isolated_database_url_requires_localhost_and_selects_e3_db():
    assert _isolated_url("postgresql+asyncpg://user:pass@localhost:5432/main") == (
        "postgresql+asyncpg://user:pass@127.0.0.1:5432/agenthub_e3_platform_1214_20261217"
    )

    try:
        _isolated_url("postgresql+asyncpg://user:pass@example.org:5432/main")
    except ValueError as exc:
        assert "dedicated local PostgreSQL" in str(exc)
    else:
        raise AssertionError("non-local database hosts must be rejected")


def test_later_interactive_turns_contribute_their_agent_run_steps():
    trials = [
        {
            "turn_count": 3,
            "runs": [
                {
                    "turn_ids": ["turn-0"],
                    "steps": [
                        {
                            "kind": "TOOL_PROPOSAL",
                            "safe_metadata": {
                                "tool_identities": ["query_customer"],
                                "arguments_hashes": ["h0"],
                            },
                        }
                    ],
                },
                {
                    "turn_ids": ["turn-1"],
                    "steps": [
                        {
                            "kind": "TOOL_PROPOSAL",
                            "safe_metadata": {
                                "tool_identities": ["query_tickets"],
                                "arguments_hashes": ["h1"],
                            },
                        }
                    ],
                },
                {
                    "turn_ids": ["turn-2"],
                    "steps": [
                        {
                            "kind": "TOOL_PROPOSAL",
                            "safe_metadata": {
                                "tool_identities": ["create_ticket"],
                                "arguments_hashes": ["h2"],
                            },
                        }
                    ],
                },
            ],
        }
    ]

    report = summarize_evidence(trials)

    assert report["run_count"] == 3
    assert report["turn_count"] == 3
    assert report["observed"]["proposed_tool_calls"]["count"] == 3
    assert report["observed"]["proposal_argument_hash_coverage"]["count"] == 3


def test_case_result_id_anchors_all_turns_even_when_no_agent_run_is_on_result():
    from types import SimpleNamespace
    from uuid import UUID

    case_id = UUID("00000000-0000-0000-0000-000000000001")
    run_ids = [UUID("00000000-0000-0000-0000-00000000000" + str(index)) for index in (2, 3, 4)]
    result_rows = [SimpleNamespace(id=case_id, status="SUCCEEDED")]
    turns = [
        SimpleNamespace(id=UUID(int=index + 10), case_id=case_id, agent_run_id=run_id)
        for index, run_id in enumerate(run_ids)
    ]
    agents = [SimpleNamespace(id=run_id, status="SUCCEEDED") for run_id in run_ids]
    steps = [
        SimpleNamespace(
            agent_run_id=run_id,
            sequence_number=1,
            kind="TOOL_PROPOSAL",
            status="SUCCEEDED",
            safe_metadata={"tool_identities": [f"tool-{index}"], "arguments_hashes": [f"h{index}"]},
        )
        for index, run_id in enumerate(run_ids)
    ]

    trials = _assemble_trials(result_rows, turns, agents, steps)
    report = summarize_evidence(trials)

    assert report["turn_count"] == 3
    assert report["run_count"] == 3
    assert report["observed"]["proposed_tool_calls"]["count"] == 3


def test_holdout_scope_requires_opt_in_exact_exposure_and_success():
    with pytest.raises(ValueError, match="explicit --include-holdout"):
        validate_report_scope(
            split="HOLDOUT", status="SUCCEEDED", include_holdout=False, exposure_exists=True
        )
    with pytest.raises(ValueError, match="exact run"):
        validate_report_scope(
            split="HOLDOUT", status="SUCCEEDED", include_holdout=True, exposure_exists=False
        )
    with pytest.raises(ValueError, match="SUCCEEDED"):
        validate_report_scope(
            split="HOLDOUT", status="RUNNING", include_holdout=True, exposure_exists=True
        )
    validate_report_scope(
        split="HOLDOUT", status="SUCCEEDED", include_holdout=True, exposure_exists=True
    )
