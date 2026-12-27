"""Small allowlist of local checks. Unknown changes get the full local plan."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NODE = r"C:\Program Files\nodejs\node.exe" if os.name == "nt" else "node"
PYTHON = sys.executable
# Reviewed synthetic fixtures only. Never glob e4_* here: that prefix also
# covers unrelated tests, and future experiments must not opt themselves in.
EVALUATION = (
    "e4_adjudication",
    "e4_aggregate",
    "e4_analytics",
    "e4_assessment_contract",
    "e4_binder",
    "e4_claim_audit",
    "e4_closed_diagnostics",
    "e4_decision_risk",
    "e4_transfer_cases",
    "e4_transfer_pairs",
    "e4_action_control",
    "e4_execution_aggregation",
    "e4_execution_snapshot",
    "e4_execution_binding",
    "e4_execution_contract",
    "e4_execution_outcomes",
    "e4_action_dialog",
    "e4_action_contrast",
    "e4_tool_outcomes",
    "e4_research_dialog",
    "e4_education_dialog",
    "e4_binding",
    "e4_ops_lab",
    "e4_refund_lab",
    "e4_stock_lab",
    "e4_stock_probe",
    "e4_tool_lab",
    "e4_closed_summary_consistency",
    "e4_reference_audit",
    "e4_closed_native",
    "e4_closed_read",
    "e4_closed_report",
    "e4_dispatch_order",
    "e4_readback_binding",
    "e4_runtime_guard",
    "e4_scholar_agreement",
    "e4_expertqa",
    "e4_agentprocess",
    "e4_experiment",
    "e4_episode_paths",
    "e4_dialog_goals",
    "e4_dialog_preflight",
    "e4_dialog_continuity",
    "e4_source_closure",
    "e4_pair_goals",
    "e4_factorial",
    "e4_proof_policy",
    "e4_history",
    "e4_history_lab",
    "e4_panel_capacity",
    "e4_decision_movement",
    "e4_casebook",
    "e4_source_binding",
    "e4_sqlite_audit",
    "e4_paired_switches",
    "e4_closed_tasks",
    "e4_code_lab",  # Mocks the container interface and forbids subprocess calls.
    "e4_code_receipt",
    "e4_consistency",
    "e4_controls",
    "e4_cross_domain",
    "e4_development",
    "e4_external_channels",
    "e4_expert_pairs",
    "e4_dialog",
    "e4_stock_dialog",
    "e4_ops_dialog",
    "e4_refund_dialog",
    "e4_schedule_dialog",
    "e4_trajectory_repeat",
    "e4_multiturn_trajectory",
    "e4_ballot_contract",
    "e4_tradeoff",
    "e4_tradeoff_guard",
    "e4_paired_order",
    "e4_paired_precision",
    "e4_repeat_movement",
    "e4_shortcut_audit",
    "e4_stability",
    "e4_efficiency",
    "e4_mqm",
    "e4_gateway",
    "e4_interview_sequence",
    "e4_judge_comparison",
    "e4_manifest",
    "e4_observations",
    "e4_ops_health",
    "e4_preflight_integration",
    "e4_profile",
    "e4_review",
    "e4_review_matrix",
    "e4_review_overlap",
    "e4_human_panel",
    "e4_panel_agreement",
    "e4_panel_predictions",
    "e4_panel_population",
    "e4_prediction_origin",
    "e4_runtime",
    "e4_assigned_gate",
    "e4_assigned_panel",
    "e4_expert_reliability",
    "e4_panel_report",
    "e4_review_design",
    "e4_preferences",
    "e4_studentbench",
)
EVALUATION_MODULES = {
    "packages/evaluation/calibration/assigned.py",
    "packages/evaluation/calibration/population.py",
    "packages/evaluation/calibration/prediction_origin.py",
    "packages/evaluation/calibration/expert_reliability.py",
    "packages/evaluation/calibration/panel_report.py",
    "packages/evaluation/calibration/preferences.py",
    "scripts/eval4_judgmentbench.py",
    "scripts/eval4_studentbench.py",
    "scripts/eval4_panel_predictions.py",
    "packages/evaluation/adjudication.py",
    "packages/evaluation/claim_audit.py",
    "packages/evaluation/claim_consistency.py",
    "packages/evaluation/closed_diagnostics.py",
    "packages/evaluation/action_control.py",
    "packages/evaluation/tool_outcomes.py",
    "packages/evaluation/execution_outcomes.py",
    "packages/evaluation/execution_snapshot.py",
    "scripts/eval4_action_dialog.py",
    "scripts/eval4_agentprocess.py",
    "scripts/eval4_dialog_goals.py",
    "scripts/eval4_dialog_preflight.py",
    "packages/evaluation/decision_movement.py",
    "scripts/eval4_research_dialog.py",
    "scripts/eval4_education_dialog.py",
    "packages/evaluation/decision_risk.py",
    "packages/evaluation/transfer_pairs.py",
    "scripts/eval4_transfer_cases.py",
    "scripts/eval4_decisions.py",
    "packages/evaluation/reference_audit.py",
    "packages/evaluation/closed_read.py",
    "packages/evaluation/closed_report.py",
    "packages/evaluation/closed_tasks.py",
    "packages/evaluation/code_receipt.py",
    "packages/evaluation/cross_domain.py",
    "packages/evaluation/environments/analytics.py",
    "packages/evaluation/environments/ops_health.py",
    "packages/evaluation/environments/preflight.py",
    "packages/evaluation/interview_sequence.py",
    "packages/evaluation/judge_comparison.py",
}
PLATFORM_EVALUATION = (
    "eval_profile_catalog",
    "eval_intent",
    "eval_intent_matches",
    "eval_intent_gateway",
    "eval_intent_guards29",
    "eval_intent_local_general",
    "coach_plan",
    "intent_benchmark",
    "intent_close30",
    "chain_audit",
    "chain_rank",
    "chain_han",
    "chain_adaptive",
    "chain_paths",
    "guarded_paths",
    "close33_isolation",
    "oral_goal_forms",
    "bridge_reader",
    "adaptive_authorization",
    "adaptive_scifact",
    "chain_reader",
    "calibrated_reader",
    "calibration_metrics",
    "chain_scifact",
    "authorized_chains",
    "project_followup",
    "project_narrative",
    "project_observation",
    "project_quantities",
    "project_spans",
    "project_binding",
    "project_binding_source",
    "bound_scoping",
    "narrative_goals",
    "project_narrative_boundaries",
    "eval_recovery_plan",
    "convergence_blocks",
    "convergence_blocks_process",
    "convergence_bridge",
    "intent_effort30",
    "action_completion",
    "action_completion_audit",
    "customer_outcome_audit",
    "interview_probe_audit",
    "interview_probe_continuity",
    "evaluation_catalog_audit",
    "full_support_audit",
    "eval_plan_coverage",
    "eval_gate_integrity",
    "eval_scenario_execution_contract",
    "eval_team_receipts",
    "eval_case_profile_d03",
    "eval08_scorer_boundaries",
    "eval_scoring_profile_v23ij",
    "eval_reducer_profile_required_v2",
    "eval08_judge_v2",
    "eval_metrics_wiring_v2",
    "m2_run_read_budget",
    "e4_manifest",
)
SCOPES = {
    "evaluation": EVALUATION,
    "platform": PLATFORM_EVALUATION,
    "provider": (
        "native_request_g4",
        "native_stream_g2",
        "native_errors_g7",
        "native_usage_g6",
        "model_gateway_contract",
        "adapter_policy_g2",
        "provider_policy_g4",
        "gateway_evaluation_stream",
        "coach_stream_runtime_v4",
        "scheduling_runtime",
    ),
    "gateway": (
        "*gateway*",
        "native_*",
        "g[3-7]_*",
        "adapter_policy_g2",
        "provider_policy_g4",
        "litellm_adapter",
        "litellm_stream_refusal",
        "stream_accepted_latency",
        "model_stream_v4",
        "review_sdk_stream_http",
        "coach_stream_runtime_v4",
        "scheduling_runtime",
        "*effort*",
        "durable_run_stream",
    ),
    "voice": ("*voice*", "convergence_practice_*", "convergence_proof_*", "convergence_inflight"),
    "coach": (
        "*coach*",
        "answer_*",
        "scheduling_runtime",
        "measurement_intent",
        "presentation_*",
        "ui_*",
        "interactive_*",
        "caption_scope",
        "convergence_project_*",
        "convergence_repo_choice",
        "convergence_inflight",
        "convergence_practice_*",
    ),
    "devtools": (
        "devtools",
        "e4_devtools",
        "ctx43_devtools",
        "convergence_plan*",
        "convergence_timings",
    ),
    "docs": (),
    "web": (),
    "all": (),
}
# These exercise existing graders on synthetic fixtures only.
SUITES = {
    "context": (
        "ctx43_access",
        "ctx43_audit",
        "ctx43_baselines",
        "ctx43_blind",
        "ctx43_budget",
        "ctx43_cases",
        "ctx43_cost",
        "ctx43_devtools",
        "ctx43_drift",
        "ctx43_experiment",
        "ctx43_faults",
        "ctx43_guard",
        "ctx43_lineage",
        "ctx43_matrix",
        "ctx43_meeting",
        "ctx43_meter",
        "ctx43_panel",
        "ctx43_protocol",
        "ctx43_readout",
        "ctx43_replay",
        "ctx43_report",
        "ctx43_retrieve",
        "ctx43_score",
        "ctx43_select",
        "ctx43_split",
        "ctx43_stats",
        "ctx43_summary",
        "ctx43_trace",
        "ctx43_trial",
        "ctx43_wire",
        "ctx43_world",
        "ctx44_audit",
        "ctx44_ballots",
        "ctx44_devcases",
        "ctx44_diagnosis",
        "ctx44_episode_review",
        "ctx44_episode_schema",
        "ctx44_experiment",
        "ctx44_gate",
        "ctx44_identity",
        "ctx44_isolation",
        "ctx44_affordances",
        "ctx44_report",
        "ctx44_long_controls",
        "ctx44_long_metrics",
        "ctx44_pairing",
        "ctx44_protocol",
        "ctx44_reservation",
        "ctx44_session",
        "ctx44_session_context",
        "ctx44_session_state",
        "ctx44_split",
        "ctx44_sufficiency",
        "ctx44_witness",
        "ctx45_shape",
        "ctx45_format",
        "ctx45_format_controls",
        "ctx45_protocol",
        "ctx45_episode_dev",
        "ctx45_episode",
        "ctx45_session",
        "ctx45_state",
        "ctx45_long_metrics",
        "ctx45_long_reconcile",
        "ctx45_native_wire",
        "ctx45_crossover",
        "ctx45_breakdown",
        "ctx45_delivery",
        "ctx45_write_guard",
        "ctx45_experiment",
        "ctx45_driver",
        "ctx45_pairing",
        "ctx46_binding",
        "ctx46_bridge",
        "ctx46_calibration",
        "ctx46_chain_audit",
        "ctx46_conflict_control",
        "ctx46_conflict_design",
        "ctx46_delivery",
        "ctx46_dev_audit",
        "ctx46_long_admission",
        "ctx46_long_audit",
        "ctx46_long_metrics",
        "ctx46_metrics",
        "ctx46_minimum_proof",
        "ctx46_panel",
        "ctx46_probes",
        "ctx46_session",
        "ctx46_status",
        "ctx46_temporal_probes",
        "ctx47_execution",
        "ctx47_time_panel",
        "ctx47_session_audit",
        "ctx47_comparison",
        "ctx47_pre_dispatch",
        "ctx47_fidelity",
        "ctx47_semantics",
        "ctx47_semantic_audit",
        "ctx47_binding",
        "ctx47_pairing",
        "ctx47_driver",
        "ctx47_experiment",
        "ctx47_delivery",
        "ctx47_metrics",
        "ctx47_route_checks",
        "ctx47_closure",
        "ctx47_paths",
        "ctx47_stop",
        "ctx48_quality",
        "ctx48_long_gold",
        "ctx48_consistency",
        "ctx48_panel",
        "ctx48_operation",
        "ctx48_operation_integration",
        "ctx48_proposal",
        "ctx48_receipt",
        "ctx48_omission",
        "ctx48_composition",
        "ctx48_composition_session",
        "ctx48_entailment",
        "ctx48_protocol",
        "ctx48_reasoning",
        "ctx48_attestation",
        "ctx48_paired",
        "ctx48_metering",
        "ctx48_recovery",
        "ctx48_native_driver",
        "ctx48_literals",
        "ctx48_followup",
        "ctx49_authority",
        "ctx49_check",
        "ctx49_coverage",
        "ctx49_driver_recheck",
        "ctx49_dynamic_metrics",
        "ctx49_flow",
        "ctx49_flow_extra",
        "ctx49_frontier",
        "ctx49_inference",
        "ctx49_integrity",
        "ctx49_intent",
        "ctx49_pairs",
        "ctx49_protocol",
        "ctx49_refusals",
        "ctx49_release_binding",
        "ctx49_release_selection",
        "ctx49_retrieval",
        "ctx49_risk",
        "ctx49_scope",
        "ctx49_semantics",
        "ctx49_state",
        "ctx50_actions",
        "ctx50_decompose",
        "ctx50_effect_metrics",
        "ctx50_gate",
        "ctx50_interruption",
        "ctx50_lineage",
        "ctx50_minimum",
        "ctx50_paths",
        "ctx50_projection_guard",
        "ctx50_protocol",
        "ctx50_release_guard",
        "ctx50_semantics",
        "ctx50_state",
        "ctx50_tool_pairs",
    ),
    "evaluation": EVALUATION,
    "platform": PLATFORM_EVALUATION,
    "transactions": (
        "e41_controls",
        "e41_studentbench",
        "e41_proposal_diagnostics",
        "e41_experiment",
        "e41_worker_adapter",
        "e41_world_matrix",
        "e41_case_preflight",
        "e41_ambiguous_projection",
        "e41_verifier_check",
        "e41_lease_safety",
        "e41_all_effects",
        "e41_trial_audit",
        "e41_transaction_metrics",
        "e41_expert_packet",
        "e41_pilot",
        "e41_compare",
        "e42_decision",
        "e42_diagnostics",
        "e42_evidence",
        "e42_gold",
        "e42_uncertainty",
    ),
    "rag": (
        "e42_bridge",
        "e42_qa_coverage",
        "e42_rag_metrics",
        "e42_retrieval_dataset",
        "e42_retrieval_dispatch",
        "e42_runtime_knowledge",
        "e42_visible_receipt",
        "public_rag_musique_data",
        "public_rag_paired_analysis",
        "public_rag_scenario_metrics",
        "public_rag_scenario_selector",
        "runtime_rag_evidence_projection",
    ),
    "voice": ("voice_transcription", "voice_fidelity_v3", "voice_generalization_v2"),
    "coach": ("coach_evaluation", "coach_lesson_grade", "coach_view_grade"),
    "gateway": ("g3_gateway_comparison", "gateway_evaluation_stream", "gateway_comparison_timing"),
}
WEB = ("test_web_regressions", "test_stream_timing", "test_voice_web_v2")


def git_files(*args: str) -> set[str]:
    data = subprocess.check_output(["git", *args], cwd=ROOT)
    return {os.fsdecode(p) for p in data.split(b"\0") if p}


class Changes(set[str]):
    """Keep deletion evidence even if a later layer recreates the same path."""

    def __init__(self):
        super().__init__()
        self.deleted: set[str] = set()

    def include_diff(self, *args: str) -> None:
        raw = subprocess.check_output(
            ["git", "diff", "--name-status", "-z", "--no-renames", *args, "--"], cwd=ROOT
        )
        fields = iter(raw.removesuffix(b"\0").split(b"\0") if raw else ())
        for status, path in zip(fields, fields, strict=True):
            name = os.fsdecode(path)
            self.add(name)
            if status not in (b"A", b"M"):
                # Also expand unresolved conflicts and type changes.
                self.deleted.add(name)


def changed_files(base: str | None = None, *, staged: bool = False) -> Changes:
    changes = Changes()
    changes.include_diff("--cached", "HEAD")
    if staged:
        return changes
    if base:
        ref = subprocess.check_output(
            ["git", "merge-base", "--", "HEAD", base], cwd=ROOT, text=True
        ).strip()
        changes.include_diff(ref, "HEAD")
    changes.include_diff()
    changes.update(git_files("ls-files", "--others", "--exclude-standard", "-z"))
    return changes


def _document(path: str) -> bool:
    file = Path(path.lower())
    suffix = file.suffix
    if path.startswith("docs/"):
        if suffix in {".md", ".rst", ".png", ".webp", ".jpg", ".jpeg"}:
            return True
        if suffix in {".txt", ".json", ".csv"}:
            # Dependency inputs and runtime settings are not prose or evidence.
            if any(
                part in {"config", "configs", "requirements", ".vscode", "runtime"}
                for part in file.parts
            ):
                return False
            tokens = file.stem.replace("-", ".").replace("_", ".").split(".")
            return not file.name.startswith((".", "requirements", "constraints")) and not (
                {
                    "package",
                    "tsconfig",
                    "jsconfig",
                    "config",
                    "settings",
                    "runtime",
                    "appsettings",
                    "deno",
                    "composer",
                    "shrinkwrap",
                }
                & set(tokens)
            )
        return path.startswith("docs/reviews/evidence/") and (
            suffix == ".log" or file.name.endswith("junit.xml")
        )
    return "/" not in path and suffix in {".md", ".rst"}


def select(files: set[str]) -> tuple[set[str], set[str]]:
    documents = {p for p in files if _document(p)}
    scopes = {"docs"} if documents else set()
    direct = documents.copy()
    fallback = (scopes | {"all"}, documents)
    if isinstance(files, Changes) and files.deleted - documents:
        return fallback
    for path in sorted(files - documents):
        name = Path(path).name
        if path.startswith("tests/unit/") and name.startswith("test_") and path.endswith(".py"):
            if (ROOT / path).is_file() and "::" not in path:
                direct.add(path)
                continue
        if name in {"package.json", "package-lock.json", "pnpm-lock.yaml", "tsconfig.json"} or any(
            k in path.lower()
            for k in (
                "contract",
                "migration",
                "schema",
                "auth",
                "permission",
                "grant",
                "privacy",
                "credential",
                "isolation",
                "access",
                "revocation",
                "repositor",
                "ledger",
                "database",
                "security",
                "models.py",
            )
        ):
            return fallback
        if path in {"scripts/eval4_gateway.py", "scripts/eval4_public_bytes.py"}:
            return fallback
        if path == "scripts/dev.py" or path.startswith("scripts/devtools/"):
            scopes.add("devtools")
        elif path in EVALUATION_MODULES or (
            path == f"scripts/{name}" and name.startswith("eval4_") and name.endswith(".py")
        ):
            scopes.add("evaluation")
            if path in {"scripts/eval4_agentprocess.py", "scripts/eval4_expertqa.py"}:
                direct.add("tests/unit/test_convergence_public_bytes.py")
        elif path.startswith("apps/web/") or path in {f"scripts/{s}.cjs" for s in WEB}:
            scopes.add("web")
        elif path.startswith("packages/model_gateway/adapters/openai_compatible/providers/"):
            scopes.add("provider")
        elif path.startswith(("packages/model_gateway/", "packages/evaluation/gateway_")):
            scopes.add("gateway")
        elif path.startswith(
            (
                "packages/voice/",
                "apps/api/voice",
                "apps/api/routes/voice",
                "packages/evaluation/voice",
                "scripts/voice_",
            )
        ):
            scopes.add("voice")
        elif path.startswith(("apps/api/coach", "apps/api/routes/coach", "scripts/coach_")):
            scopes.add("coach")
        else:
            return fallback
    return scopes, direct


def pytest_step(label: str, targets: list[str]):
    return label, [PYTHON, "-m", "pytest", "--tb=short", "-m", "not integration", *targets]


def plan(scopes: set[str], direct: set[str]):
    documents = {p for p in direct if _document(p)}
    if scopes & {"docs", "all"}:
        yield "docs", [PYTHON, "-m", "scripts.convergence_docs", *sorted(documents)]
    if "all" in scopes:
        yield pytest_step("unit:all", ["tests/unit"])
    else:
        paths = direct - documents
        for scope in sorted(scopes):
            for pattern in SCOPES[scope]:
                found = list((ROOT / "tests/unit").glob(f"test_{pattern}.py"))
                if not found:
                    raise ValueError(f"Missing unit tests for {pattern}")
                paths.update(p.relative_to(ROOT).as_posix() for p in found)
        if paths:
            tag = "+".join(sorted(scopes - {"web", "docs"})) or "changed"
            yield pytest_step(f"unit:{tag}", sorted(paths))
    related = {"test_stream_timing": {"gateway", "provider"}, "test_voice_web_v2": {"voice"}}
    for script in WEB:
        if scopes & {"web", "all"} or scopes & related.get(script, set()):
            yield script, [NODE, f"scripts/{script}.cjs"]
