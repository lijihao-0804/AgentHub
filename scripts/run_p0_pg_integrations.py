"""Run the P0 regression suites locally with python -m scripts.run_p0_pg_integrations."""

import os
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config

SUITES = [
    "tests/integration/test_approval_reconcile.py",
    "tests/integration/test_enhancement3a_mcp_connections.py",
    "tests/integration/test_enhancement3bc_mcp_import.py",
    "tests/integration/test_enhancement3bc_mcp_read_runtime.py",
    "tests/integration/test_enhancement3bc_mcp_write_approval.py",
    "tests/integration/test_m4a_publish.py",
    "tests/integration/test_eval07_runner.py",
    "tests/unit/test_api_receipt_connectors.py",
    "tests/unit/test_mcp_write_strategy.py",
    "tests/unit/test_ce01_runtime_config.py",
    "tests/unit/test_eval07_runner.py",
]


HARDENING_SUITES = [
    "tests/unit/test_ae6b_interactive.py",
    "tests/integration/test_audit_memory_store.py::test_postgres_relevance_owner_expiry_and_stale_digest",
] + [
    f"tests/integration/test_{name}.py"
    for name in (
        "audit_frozen_experiment",
        "rt04_wait_deadline",
        "eval_holdout_enforced_p3",
        "m6b_observability",
        "plat07_hourly",
        "rt06_approval_round",
        "run_maintenance",
        "research_checkpoint",
        "research_attempt_limits_pg",
        "approval_resume_and_binding_safety",
        "approval_usage_resume",
        "m5a_approval_runtime",
        "hidden_memory_worker",
        "long_term_memory_hardening",
        "memory_extraction_outcomes_r1",
        "memory_extraction_recovery",
        "ae6b_interactive_driver",
        "eval_online_v26",
        "eval_rescore_execution_p3",
        "eval_profile_service_v23",
        "eval_experiment_runtime_binding_ic01",
        "eval_http_api_e2e_final20",
        "eval_strict_judge",
        "eval_contamination_preflight",
        "eval_semantic_preflight",
        "eval_run_blind_review",
        "eval_retrieval_interventions",
        "eval_gate_frozen_plan",
        "eval_safe_reliability",
        "eval_calibration_bounds",
        "eval_trial_integrity",
        "eval_p0a_replay",
        "eval_p0b_effects",
        "m5a_checkpoint_runtime",
        "langgraph_checkpoint_serde_restore",
        "summary_checkpoint_durability_m4",
        "hidden_runtime_recovery",
        "memory_dispatch_intent",
        "memory_quality",
        "m75c_runtime_ux",
        "m4d_streaming_budget",
        "m7b_experiments",
        "m7c_experiment_runner",
        "m7ef_ablation_release_gate",
        "m7h_unified_evaluation",
        "eval_profile_persisted_d03",
        "eval_concurrency_ic04",
        "eval_env_registry_v26c",
        "eval_scoring_runs_v25",
        "eval_scoring_contract_regate",
        "eval_calibration_service_v24",
        "eval_profile_v23",
        "eval_approval_cancel",
        "eval_dispatch_guard_v21c",
        "eval_approval_evidence_ic13",
        "eval_evidence_collection_ic13",
        "eval_gate_profile_negative_final20",
        "eval_v2_multi_scenario_v27",
        "eval_regate_v3_repeat_policy",
        "eval_policy_lifecycle_v21h",
        "eval_close04_unexpected_approval",
        "eval_phase4_customer_e2e",
        "eval_phase4_research_e2e",
        "eval_phase4_tool_ops_e2e",
    )
]


STRESS_SUITES = [
    "tests/unit/test_ce_audit3.py",
    *(
        f"tests/integration/test_{name}.py"
        for name in (
            "mcp_process_load",
            "mcp_rate_redis",
            "mcp_sync_postgres",
            "memory_partition_races",
            "research_process_recovery",
            "research_lease_pg",
            "rt_recovery_load",
            "eval_celery_delivery",
            "eval_trial_integrity",
            "rag_docker_stress",
            "plat_load",
            "mcp_resolver_scale",
            "eval_origin_index",
        )
    ),
]


RECOVERY_SUITES = [
    f"tests/integration/test_{name}.py"
    for name in (
        "eval_celery_delivery",
        "eval_online_recovery",
        "eval_online_origin",
        "eval_online_worker_rls",
        "eval_drift_delivery",
        "quota_failover",
        "mcp_failover",
        "node_recovery",
        "rag_memory_recovery",
    )
]


INTERACTIVE_QUEUE_SUITES = [
    "tests/integration/test_ae6b_claim_lock.py",
    "tests/integration/test_ae6b_cleanup_reconcile.py",
    "tests/integration/test_ae6b_experiment_protocol.py",
    "tests/integration/test_ae6b_interactive_driver.py",
    "tests/integration/test_ae6b_lifecycle.py",
    "tests/integration/test_ae6b_lifecycle_migration.py",
    "tests/integration/test_ae6b_queue.py",
    "tests/integration/test_ae6b_queue_cleanup_cancel.py",
    "tests/integration/test_ae6b_queue_crash.py",
    "tests/integration/test_ae6b_queue_credentials.py",
    "tests/integration/test_ae6b_queue_limits.py",
    "tests/integration/test_ae6b_queue_routing.py",
    "tests/integration/test_ae6b_recovery.py",
    "tests/integration/test_ae6b_runner_fencing.py",
    "tests/integration/test_ae6b_s1_portability.py",
    "tests/integration/test_ae6b_stable_preparation.py",
    "tests/integration/test_m7a_evaluation_datasets.py",
    "tests/integration/test_interactive_v2_service_opt_in.py",
]


EVALUATION_CONTROLS = [
    "tests/unit/test_evaluation_judge_controls.py",
    "tests/unit/test_evaluation_budget_frontier.py",
    "tests/unit/test_interactive_v22.py",
    "tests/integration/test_eval_layer2_dataset_slots.py",
    "tests/integration/test_eval_interactive_snapshot_binding_pg.py",
    "tests/integration/test_eval_effect_attribution.py",
    "tests/integration/test_eval_p1_factorial.py",
    "tests/integration/test_eval_retrieval_contamination.py",
]


def docker(*args):
    host = (
        "npipe:////./pipe/dockerDesktopLinuxEngine"
        if sys.platform == "win32"
        else "unix:///var/run/docker.sock"
    )
    return subprocess.check_output(["docker", "--host", host, *args], text=True, timeout=60).strip()


@contextmanager
def disposable_redis():
    container = docker(
        "run", "--pull=never", "--rm", "-d", "-p", "127.0.0.1::6379", "redis:7-alpine"
    )
    try:
        address, port = docker("port", container, "6379/tcp").split(":")
        if address != "127.0.0.1" or not 1024 <= int(port) <= 65535 or int(port) == 6379:
            raise RuntimeError("Expected a dedicated loopback port")
        for _ in range(30):
            try:
                if docker("exec", container, "redis-cli", "ping") == "PONG":
                    break
            except subprocess.CalledProcessError:
                pass
            time.sleep(0.2)
        else:
            raise RuntimeError("Disposable Redis did not start")
        yield port
    finally:
        docker("stop", "-t", "2", container)


@contextmanager
def disposable_pg():
    name = f"p0_test_{uuid4().hex}"
    password = uuid4().hex
    container = docker(
        "run",
        "--pull=never",
        "--rm",
        "-d",
        "--tmpfs",
        "/var/lib/postgresql/data",
        "-p",
        "127.0.0.1::5432",
        "-e",
        f"POSTGRES_DB={name}",
        "-e",
        f"POSTGRES_PASSWORD={password}",
        "postgres:16-alpine",
    )
    try:
        address, port = docker("port", container, "5432/tcp").split(":")
        if address != "127.0.0.1" or not 1024 <= int(port) <= 65535 or int(port) == 5432:
            raise RuntimeError("Expected a dedicated loopback port")
        for _ in range(100):
            try:
                docker("exec", container, "pg_isready", "-h", address, "-U", "postgres", "-d", name)
                break
            except subprocess.CalledProcessError:
                time.sleep(0.2)
        else:
            raise RuntimeError("Disposable PostgreSQL did not start")
        yield f"postgresql+asyncpg://postgres:{password}@{address}:{port}/{name}"
    finally:
        docker("stop", "-t", "2", container)


def main():
    # This process is dedicated to pytest. Keep local secrets and DB overrides out.
    for key in list(os.environ):
        if key.startswith(("AGENTHUB_", "CELERY_", "DOCKER_", "PG", "PYTEST_")):
            del os.environ[key]
    stress = "--stress" in sys.argv[1:]
    recovery = "--recovery" in sys.argv[1:]
    controls = "--evaluation-controls" in sys.argv[1:]
    review = "--evaluation-review" in sys.argv[1:]
    interactive_queue = "--interactive-queue" in sys.argv[1:]
    beat = "--beat" in sys.argv[1:]
    real_visibility = "--real-visibility" in sys.argv[1:]
    if controls:
        os.environ["AGENTHUB_EVAL_DEV_DOCKER"] = "1"
        os.environ["AGENTHUB_SLOT_DOCKER"] = "1"
    if stress:
        os.environ["AGENTHUB_RESOLVER_SCALE"] = "1"
        os.environ["ORIGIN_INDEX_LOCAL_PG"] = "1"
    if beat:
        os.environ["AGENTHUB_RT07_DOCKER"] = "1"
    if real_visibility:
        os.environ["AGENTHUB_TEST_REAL_VISIBILITY"] = "1"
    with ExitStack() as stack:
        url = stack.enter_context(disposable_pg())
        if interactive_queue:
            isolated = stack.enter_context(disposable_redis())
            queue_url = f"redis://127.0.0.1:{isolated}/4"
            os.environ.update(
                AGENTHUB_AE6B_REDIS_URL=queue_url,
                AGENTHUB_REDIS_URL=queue_url,
                AGENTHUB_CREDENTIAL_MASTER_KEY="",
                LITELLM_LOCAL_MODEL_COST_MAP="True",
            )
        if stress or recovery:
            port = stack.enter_context(disposable_redis())
            if recovery:
                os.environ.update(
                    AGENTHUB_TEST_REDIS_URL=f"redis://127.0.0.1:{port}/3",
                    AGENTHUB_RUN_MCP_FAILOVER="1",
                    AGENTHUB_RUN_QUOTA_FAILOVER="1",
                    AGENTHUB_RAG_RECOVERY_DOCKER="1",
                    AGENTHUB_NODE_TEST="1",
                )
            os.environ.update(
                AGENTHUB_TEST_CE_RESTART="1",
                AGENTHUB_RUN_MCP_LOAD="1",
                AGENTHUB_MCP_POSTGRES="1",
                AGENTHUB_RAG01_DOCKER="1",
                AGENTHUB_RAG05_DOCKER="1",
                AGENTHUB_MA_TEST_REDIS_URL=f"redis://127.0.0.1:{port}/1",
                AGENTHUB_REDIS_URL=f"redis://127.0.0.1:{port}/2",
                PLAT04_DISPOSABLE_REDIS_PORT=port,
                PLAT_LOAD_DISPOSABLE="1",
            )
        os.environ.update(
            AGENTHUB_DATABASE_URL=url,
            AGENTHUB_TEST_DATABASE_URL=url,
            AGENTHUB_CONTAMINATION_DISPOSABLE_URL=url,
            AGENTHUB_TESTING="true",
            AGENTHUB_ENVIRONMENT="test",
            AGENTHUB_EVAL07_DOCKER="1",
            PLAT07_DISPOSABLE_ROLE_TEST="1",
        )
        from packages.core.config.settings import Settings, get_settings
        from scripts.bootstrap_checkpoint import bootstrap

        Settings.model_config["env_file"] = None
        get_settings.cache_clear()
        if get_settings().database_url != url:
            raise RuntimeError("Refusing to migrate a different database")
        config = Config("alembic.ini")
        command.upgrade(config, "head")
        if "--hardening" in sys.argv[1:]:
            # Exercise both directions only against the freshly created test instance.
            command.downgrade(config, "0084_eval_gate_partial_identity")
            command.upgrade(config, "head")
        bootstrap(url)
        if review:
            # Round-trip only this migration, on a freshly bootstrapped disposable DB.
            command.downgrade(config, "0097_eval_case_agent_run")
            command.upgrade(config, "head")
            return pytest.main(
                [
                    "-o",
                    "addopts=",
                    "-ra",
                    "--tb=short",
                    "-p",
                    "no:cacheprovider",
                    "tests/integration/test_eval_run_blind_review.py",
                    "tests/integration/test_eval_strict_judge.py",
                    "tests/integration/test_eval_semantic_preflight.py",
                    "tests/integration/test_m7b_experiments.py::test_semantic_chunk_coverage_is_frozen_before_run",
                    "tests/integration/test_m7b_experiments.py::test_m7b_latest_knowledge_is_frozen_at_variant_creation",
                    "tests/integration/test_eval_contamination_preflight.py",
                ]
            )
        # EVAL-07 owns its own independent Docker fixture and migration.
        suites = (
            []
            if any((stress, recovery, controls, beat, real_visibility, interactive_queue))
            else list(SUITES)
        )
        if "--hardening" in sys.argv[1:]:
            suites = [*SUITES, *HARDENING_SUITES]
        if stress:
            suites.extend(STRESS_SUITES)
        if recovery:
            suites.extend(RECOVERY_SUITES)
            suites.append(
                "tests/integration/test_eval_celery_real_visibility.py"
                "::test_dual_delivery_after_short_idle_timeout"
            )
        if controls:
            suites.extend(EVALUATION_CONTROLS)
        if interactive_queue:
            suites.extend(INTERACTIVE_QUEUE_SUITES)
        if beat:
            suites.append("tests/integration/test_recovery_beat_live.py")
        if real_visibility:
            suites.append(
                "tests/integration/test_eval_celery_real_visibility.py"
                "::test_idle_worker_recovers_both_crashes_at_actual_default_expiry"
            )
        suites = list(dict.fromkeys(suites))
        return pytest.main(
            [
                "-o",
                "addopts=",
                "-ra",
                "--tb=short",
                "-p",
                "no:cacheprovider",
                *(["-s"] if real_visibility and len(suites) == 1 else []),
                *suites,
            ]
        )


if __name__ == "__main__":
    sys.exit(main())
