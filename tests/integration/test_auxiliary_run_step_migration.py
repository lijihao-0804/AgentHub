"""Opt-in, isolated PostgreSQL acceptance of existing auxiliary step writers.

AGENTHUB_TEST_ADMIN_DATABASE_URL must name local PostgreSQL. This test creates
unique databases and retains them for audit; it never migrates the supplied DB.
Provider calls are replaced by the existing deterministic selector fixture.
"""

import asyncio
import json
import os
import subprocess
import sys
from dataclasses import replace
from decimal import Decimal
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import DBAPIError

from packages.agent_runtime.graph.execution_lease import run_execution_lease
from packages.agent_runtime.models import AgentRun, RunStep
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.agent_runtime.runtime_service import AgentRunService
from packages.control_plane.services import TenantService
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.core.execution_context.models import PrincipalContext
from packages.evaluation.run_adapter import RunGovernance
from packages.tools.contracts import ToolResult
from tests.support.disposable_postgres import loopback_admin_url
from tests.support.migration_run_seed import seed_migration_run
from tests.unit.test_complementary_search_product import fixture

ADMIN = os.environ.get("AGENTHUB_TEST_ADMIN_DATABASE_URL", "").strip()
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not ADMIN, reason="Local admin URL required"),
]


def _migrate(url, target, *, downgrade=False):
    previous = os.environ.get("AGENTHUB_DATABASE_URL")
    os.environ["AGENTHUB_DATABASE_URL"] = url.render_as_string(hide_password=False)
    get_settings.cache_clear()
    try:
        (command.downgrade if downgrade else command.upgrade)(Config("alembic.ini"), target)
    finally:
        if previous is None:
            os.environ.pop("AGENTHUB_DATABASE_URL", None)
        else:
            os.environ["AGENTHUB_DATABASE_URL"] = previous
        get_settings.cache_clear()


def _snapshot(engine):
    with engine.connect() as conn:
        return {
            "version": conn.scalar(text("SELECT version_num FROM alembic_version")),
            "rows": conn.execute(text("SELECT row_to_json(s)::text FROM run_steps s ORDER BY id"))
            .scalars()
            .all(),
            "indexes": conn.execute(
                text(
                    "SELECT indexrelid, pg_get_indexdef(indexrelid) FROM pg_index "
                    "WHERE indrelid = 'run_steps'::regclass ORDER BY indexrelid"
                )
            ).all(),
            "constraint": conn.scalar(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'run_steps'::regclass AND conname = 'ck_run_steps_kind'"
                )
            ),
        }


def _writer_evidence(engine):
    # Compare every step and its billed Run on columns common to head and 0056.
    with engine.connect() as conn:
        return conn.execute(
            text("""
                SELECT s.id, s.workspace_id, s.agent_run_id, s.sequence_number,
                       s.kind, s.status, s.safe_metadata, s.created_at,
                       r.status, r.total_input_tokens, r.total_output_tokens,
                       r.total_tokens, r.total_cost_amount, r.cost_currency
                FROM run_steps s JOIN agent_runs r ON r.id = s.agent_run_id
                ORDER BY s.id
            """)
        ).all()


async def _seed_run(factory, historical=()):
    async with factory() as session:
        run = await seed_migration_run(session)
        await session.execute(
            text("""
                INSERT INTO run_steps (id, workspace_id, agent_run_id, sequence_number,
                    kind, status, safe_metadata)
                VALUES (:id, :workspace, :run, :sequence, :kind, 'SUCCEEDED',
                    '{"synthetic": true}')
            """),
            [
                dict(id=uuid4(), workspace=run.workspace_id, run=run.id, sequence=i, kind=kind)
                for i, kind in enumerate(("PREPARE", *historical))
            ],
        )
        await session.commit()
        return run.id, run.workspace_id, run.agent_version_id


async def _exercise(factory, mode):
    from benchmarks.public_rag.consumer_replay import _Session
    from packages.tools.builtins.search_knowledge import search_knowledge

    run_id, workspace_id, version_id = await _seed_run(factory)
    # Only the head exercise can use today's ORM. The historical seed above
    # must remain compatible with both 0055 and 0056.
    async with factory() as session:
        run = await session.get(AgentRun, run_id)
        assert run is not None and (run.workspace_id, run.agent_version_id) == (
            workspace_id,
            version_id,
        )
        principal = PrincipalContext(
            request_id=uuid4().hex, trace_id=uuid4().hex, user_id=str(run.created_by)
        )
        access = await TenantService().get_workspace_access(
            session, principal=principal, workspace_id=workspace_id
        )
    actor = access.context
    assert actor.user_id == str(run.created_by) and actor.workspace_id == str(workspace_id)
    assert {"agent_run", "knowledge_run", "tool_run"} <= actor.permissions

    ctx, tool, base, gateway = fixture(
        output='{"selected_ids":[42]}' if mode == "failure" else '{"selected_ids":[2]}',
        opt_in=mode != "disabled",
    )
    plan = ctx.selector_binding[1]
    plan = replace(
        plan,
        primary=replace(plan.primary, workspace_id=workspace_id),
        fallbacks=tuple(replace(p, workspace_id=workspace_id) for p in plan.fallbacks),
    )
    service = AgentRunService(
        factory,
        run_governance=RunGovernance(),
        model_gateway_factory=lambda _: SimpleNamespace(
            prepare_resolved=AsyncMock(return_value=gateway)
        ),
        summary_request_counter=None,
    )

    async def execute(**kwargs):
        data = await search_knowledge(
            replace(
                ctx,
                workspace_context=kwargs["context"],
                agent_version_id=kwargs["agent_version_id"],
                tool_call_id=kwargs["tool_call_id"],
                selector_binding=kwargs.get("selector_binding"),
            ),
            tool,
            kwargs["arguments"],
            _Session,
            retriever=base,
        )
        return ToolResult.success(data)

    service.tool_runtime = SimpleNamespace(execute=execute)
    runtime = {"max_parallel_reads": 1}
    if mode == "budget":
        runtime["max_cost_micro_usd"] = 1
    async with run_execution_lease(
        factory, workspace_id, run_id, allowed_statuses={"RUNNING"}
    ) as owner:
        assert owner is not None
        graph = _AgentRunGraph(service, actor, run, execution_owner_token=owner)
        update = await graph.read_execute(
            {
                "spec": SimpleNamespace(model_plan=plan),
                "tool_definitions": {"search_knowledge": tool},
                "pending_tool_calls": [
                    {
                        "name": "search_knowledge",
                        "arguments": {"query": "q", "limit": 2},
                        "tool_call_id": "synthetic-call",
                    }
                ],
                "runtime": runtime,
                "model_round_count": 1,
                "usage_records": [],
            }
        )
        await service._complete_run(
            actor,
            run_id,
            execution_owner_token=owner,
            status="SUCCEEDED",
            final_output="Deterministic synthetic completion",
            failure_code=None,
            model_step_count=1,
            tool_call_count=1,
            usage_records=update["usage_records"],
            pending_finish={"safe_metadata": {"synthetic": True}},
        )
    # This is a fresh session after both the graph step commits and completion
    # commit. Do not mistake the returned in-memory usage for durable Run totals.
    async with factory() as session:
        persisted_run = await session.get(AgentRun, run_id)
        assert persisted_run.status == "SUCCEEDED"
        assert persisted_run.physical_read_count == update["physical_read_count"] == 1
        assert persisted_run.execution_owner is None
        steps = list(
            await session.scalars(
                select(RunStep)
                .where(RunStep.agent_run_id == run_id)
                .order_by(RunStep.sequence_number)
            )
        )
    kinds = [step.kind for step in steps]
    data = update["executed_observations"]["synthetic-call"].data
    if mode == "disabled":
        assert kinds == ["PREPARE", "TOOL_EXECUTE", "FINISH"]
        assert "evidence_selection" not in data
        gateway.generate_resolved.assert_not_awaited()
    else:
        assert "EVIDENCE_SELECTION" in kinds
        receipt = data["evidence_selection"][0]
        if mode == "budget":
            assert "AUXILIARY_MODEL" not in kinds
            assert receipt["reason"] == "cost_budget_unpriced_selector"
            gateway.generate_resolved.assert_not_awaited()
        else:
            assert "AUXILIARY_MODEL" in kinds
            gateway.generate_resolved.assert_awaited_once()
            assert receipt["status"] == ("fallback" if mode == "failure" else "selected")
            assert update["usage_records"][0]["usage"]["total_tokens"] == 38
            assert persisted_run.total_input_tokens == 33
            assert persisted_run.total_output_tokens == 5
            assert persisted_run.total_tokens == 38
            assert persisted_run.total_cost_amount == Decimal(".0003")
            assert persisted_run.cost_currency == "USD"
            auxiliary = next(step for step in steps if step.kind == "AUXILIARY_MODEL")
            assert auxiliary.safe_metadata["total_tokens"] == 38
            assert auxiliary.safe_metadata["cost_status"] == "REPORTED"
            selection = next(step for step in steps if step.kind == "EVIDENCE_SELECTION")
            assert selection.safe_metadata["status"] == receipt["status"]
    return [record["chunk_id"] for record in data["results"]]


async def _seed_history(factory):
    historical = (
        "MODEL",
        "TOOL_PROPOSAL",
        "POLICY",
        "TOOL_EXECUTE",
        "OBSERVATION",
        "APPROVAL_WAIT",
        "ACTION",
        "RECONCILIATION",
        "SUMMARY",
        "GUARD",
        "FINISH",
    )
    await _seed_run(factory, historical)


@pytest.mark.parametrize("path", ["upgrade", "fresh"])
def test_isolated_postgresql_full_migrations_runtime_and_safe_downgrade(path):
    admin = loopback_admin_url(ADMIN)
    name = "agenthub_step_accept_" + path + "_" + uuid4().hex[:12]
    admin_engine = create_engine(admin, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.exec_driver_sql(f'CREATE DATABASE "{name}"')
    finally:
        admin_engine.dispose()
    url = admin.set(database=name)
    engine = create_engine(url)

    async def with_factory(action):
        db_engine, factory = create_database(
            url.set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)
        )
        try:
            return await action(factory)
        finally:
            await db_engine.dispose()

    try:
        _migrate(url, "0055_support_records" if path == "upgrade" else "0056_auxiliary_run_steps")
        asyncio.run(with_factory(_seed_history))
        before = _snapshot(engine)
        if path == "upgrade":
            _migrate(url, "0056_auxiliary_run_steps")
        after = _snapshot(engine)
        assert after["version"] == "0056_auxiliary_run_steps"
        assert after["rows"] == before["rows"] and after["indexes"] == before["indexes"]
        # With no new-kind rows, downgrade and re-upgrade preserve all evidence.
        _migrate(url, "0055_support_records", downgrade=True)
        reverted = _snapshot(engine)
        assert reverted["rows"] == before["rows"] and reverted["indexes"] == before["indexes"]
        assert "AUXILIARY_MODEL" not in reverted["constraint"]
        _migrate(url, "0056_auxiliary_run_steps")
        # The real writer reads newer run columns and budget tables. Exercise it
        # at head, then carry its committed evidence back across the 0056 boundary.
        _migrate(url, "head")
        outputs = {}
        for mode in ("disabled", "selected", "failure", "budget"):
            outputs[mode] = asyncio.run(with_factory(partial(_exercise, mode=mode)))
        assert outputs["disabled"] == outputs["failure"] == outputs["budget"]
        written = _writer_evidence(engine)
        _migrate(url, "0056_auxiliary_run_steps", downgrade=True)
        assert _writer_evidence(engine) == written
        retained = _snapshot(engine)
        assert retained["version"] == "0056_auxiliary_run_steps"
        with pytest.raises(DBAPIError, match="0056 downgrade refused"):
            _migrate(url, "0055_support_records", downgrade=True)
        assert _snapshot(engine) == retained
        assert _writer_evidence(engine) == written
        assert retained["indexes"] == before["indexes"]
        assert set(before["rows"]).issubset(retained["rows"])
        old_checkout = os.environ.get("AGENTHUB_OLD_READ_CHECKOUT")
        if old_checkout:
            probe = Path("tests/support/read_auxiliary_steps_old_checkout.py").resolve()
            old_read = subprocess.run(
                [sys.executable, "-B", str(probe)],
                cwd=old_checkout,
                check=True,
                capture_output=True,
                text=True,
                env=dict(
                    os.environ,
                    PYTHONPATH=str(Path(old_checkout).resolve()),
                    AGENTHUB_READBACK_DATABASE_URL=url.set(
                        drivername="postgresql+asyncpg"
                    ).render_as_string(hide_password=False),
                ),
            )
            readback = json.loads(old_read.stdout)
            assert readback["commit"] == "c2240b1b06be4ab4a19f9a60a372a16b1d1c49d4"
            assert readback["auxiliary_rows"] == 2 and readback["selection_rows"] == 3
            assert readback["completed_usage_runs"] == 2
            print("old_checkout_readback=" + json.dumps(readback, sort_keys=True))
        print(f"isolated_database={name}; migration_path={path}; provider_requests=0")
    finally:
        engine.dispose()
