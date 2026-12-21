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
        )
    ),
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
        if key.startswith(("AGENTHUB_", "DOCKER_", "PG", "PYTEST_")):
            del os.environ[key]
    stress = "--stress" in sys.argv[1:]
    with ExitStack() as stack:
        url = stack.enter_context(disposable_pg())
        if stress:
            port = stack.enter_context(disposable_redis())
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
        # EVAL-07 owns its own independent Docker fixture and migration.
        suites = [] if stress else list(SUITES)
        if "--hardening" in sys.argv[1:]:
            suites = [*SUITES, *HARDENING_SUITES]
        if stress:
            suites.extend(STRESS_SUITES)
        return pytest.main(
            ["-o", "addopts=", "-ra", "--tb=short", "-p", "no:cacheprovider", *suites]
        )


if __name__ == "__main__":
    sys.exit(main())
