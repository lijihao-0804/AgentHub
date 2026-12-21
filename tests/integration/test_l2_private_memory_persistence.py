import json
from dataclasses import replace

import pytest

from apps.api.routes.agents import _memory_response
from apps.worker.tasks import memories as worker
from packages.memory.contracts import MemoryCandidate
from packages.memory.service import MemoryAdminService
from packages.memory.store import SqlAlchemyMemoryStore
from tests.integration.test_hidden_memory_worker import (
    _job,
    _memory_rows,
    _RecordingAdapter,
    _seed_run,
    _workspace_context,
)
from tests.integration.test_long_term_memory_hardening import (
    _seed_workspace,
)
from tests.integration.test_long_term_memory_hardening import (
    db_factory as db_factory,
)
from tests.integration.test_long_term_memory_hardening import (
    migrated_database as migrated_database,
)
from tests.integration.test_memory_extraction_recovery import (
    gateway,
    run_extraction,
    stale_job,
)
from tests.integration.test_memory_extraction_recovery import (
    pytestmark as pytestmark,
)

SECRET = "sk-L2SyntheticMarker123456789"
GOOD = "Release day is Friday"
SOURCE = f"Use UTC for reports {SECRET}. {GOOD}"
MIXED = [
    {"content": "Use UTC for reports", "kind": "FACT", "evidence": SOURCE},
    {"content": SECRET, "kind": "FACT", "evidence": GOOD},
    {"content": GOOD, "kind": "FACT", "evidence": GOOD},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fresh", "recover", "revoked", "direct"])
async def test_private_candidate_persistence(db_factory, monkeypatch, mode):
    workspace, agent = await _seed_workspace(db_factory)
    run, _ = await _seed_run(db_factory, workspace, agent, input_text=SOURCE, memory_scope="USER")
    adapter = _RecordingAdapter(json.dumps({"memories": MIXED}))
    gateway(monkeypatch, adapter)
    if mode in {"recover", "revoked"}:
        await stale_job(db_factory, workspace, run, [*MIXED[:2], dict(MIXED[2], extra=SECRET)])
    if mode == "revoked":
        original = worker.TenantService.get_workspace_access

        async def revoked(self, *args, **kwargs):
            access = await original(self, *args, **kwargs)
            return replace(
                access,
                context=access.context.model_copy(
                    update={"permissions": access.context.permissions - {"agent_run"}}
                ),
            )

        monkeypatch.setattr(worker.TenantService, "get_workspace_access", revoked)

    if mode == "direct":
        await SqlAlchemyMemoryStore(db_factory).record(
            workspace_id=workspace,
            agent_id=agent,
            thread_id=run.thread_id,
            source_run_id=run.id,
            owner_user_id=run.created_by,
            candidates=tuple(MemoryCandidate(**entry) for entry in MIXED),
        )
    else:
        await run_extraction(workspace, run)
        job = await _job(db_factory, workspace, run.id)
        assert adapter.calls == int(mode == "fresh")
        if mode == "revoked":
            assert job.status == "SKIPPED" and job.failure_code == "AGENT_RUN_FORBIDDEN"
            assert job.candidate_payload in (None, [])
            assert not await _memory_rows(db_factory, workspace, agent)
            return
        assert job.status == "COMPLETED" and job.candidate_payload == [MIXED[2]]

    (row,) = await _memory_rows(db_factory, workspace, agent)
    assert row.owner_user_id == run.created_by and row.content == GOOD
    assert row.provenance["evidence"] == GOOD and SECRET not in json.dumps(row.provenance)
    context = await _workspace_context(db_factory, workspace, run.created_by)
    async with db_factory() as session:
        page = await MemoryAdminService().list_for_agent(session, context, agent_id=agent)
        (item,) = page.items
        response = _memory_response(item)
        assert response.content == GOOD and SECRET not in response.model_dump_json()
