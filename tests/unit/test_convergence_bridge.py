"""Real temporary BlockLedger, synthetic native rows, no PostgreSQL or provider."""

from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine

from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.reproducibility import case_execution_key
from scripts import ctx_block_bridge as bridge
from scripts.ctx43_panel import digest
from scripts.ctx_blocks import BlockLedger
from tests.unit.test_ctx43_audit import _pair

pytestmark = pytest.mark.asyncio


@pytest.fixture
def block(tmp_path, monkeypatch):
    run, item = uuid4(), uuid4()
    context = WorkspaceExecutionContext(
        workspace_id=str(uuid4()),
        permissions={"evaluation_manage", "evaluation_run"},
        organization=dict(
            principal=dict(request_id="test", trace_id="test", user_id=str(uuid4())),
            organization_id=str(uuid4()),
            org_role="MEMBER",
        ),
    )
    subject = digest([context.workspace_id, context.user_id, str(run)])
    native, receipts = _pair()
    requests = ("synthetic-baseline", "synthetic-candidate")
    plan, rows, ids = [], [], {}
    for i, (entry, receipt, key) in enumerate(zip(native, receipts, requests, strict=True)):
        variant = uuid4()
        slot = bridge.FrozenSlot(
            UUID(entry["slot"]), 0, receipt["arm"], 0, digest(str(variant)), digest(str(item))
        )
        plan.append(slot)
        ids[slot.case_id] = key
        receipt.update(
            request_hash=sha256(key.encode()).hexdigest(),
            run_id=str(run),
            subject=subject,
            limited=i == 0,
        )
        if i == 0:
            receipt["usage"][0]["limited"] = True
        observation = entry["obs"]
        observation.update(
            category="PREFIX_REGRESSION",
            driver_version="ctx50-1",
            field_sources={"proposed_action": "ctx50_validated_proposal"},
            variant_hash=slot.variant_hash,
            input_hash=slot.input_hash,
            result_digest=digest(receipt),
        )
        rows.append(
            SimpleNamespace(
                id=slot.case_id,
                ordinal=slot.ordinal,
                label=slot.arm,
                repetition_index=slot.rep,
                variant_hash=slot.variant_hash,
                experiment_variant_id=variant,
                dataset_item_id=item,
                case_execution_key=case_execution_key(run, variant, item, slot.rep),
                completed_at=datetime.now(UTC),
                status=entry["status"],
                failure_code=entry["code"],
                cost_currency="CNY",
                cost_amount=Decimal(entry["charge"]),
                input_tokens=entry["inputs"],
                output_tokens=entry["outputs"],
                total_tokens=136,
                cached_tokens=receipt["cached_tokens"],
                observation=observation,
                protocol="ctx50-evidence-v1",
            )
        )

    # Keep the bridge's transaction and scope checks. Only the native DB is a double.
    factory, session = MagicMock(), MagicMock()
    factory.return_value.__aenter__.return_value = session
    session.bind = MagicMock(spec=AsyncEngine)
    session.bind.dialect = postgresql.dialect()
    session.in_transaction.return_value = False
    session.execute = AsyncMock(return_value=SimpleNamespace(all=lambda: rows))
    access = AsyncMock(return_value=SimpleNamespace(context=context))
    monkeypatch.setattr(bridge.TenantService, "get_workspace_access", access)
    spec = digest([subject, str(run)])

    def open_ledger(name="block"):
        return BlockLedger(tmp_path / name, manifest=spec, requests=requests, block_size=2)

    async def recover(ledger, **kwargs):
        return await bridge.recover_scores(
            factory,
            context,
            run_id=run,
            spec_hash=spec,
            plan=plan,
            request_ids=ids,
            receipts=receipts[::-1],
            ledger=ledger,
            **kwargs,
        )

    return SimpleNamespace(
        open=open_ledger,
        recover=recover,
        session=session,
        rows=rows,
        receipts=receipts,
        requests=requests,
        ids=ids,
        access=access,
        context=context,
    )


def _meter(block, *, last="settled", tokens=125):
    with block.open() as ledger:
        assert ledger.expose() is True
        for i, key in enumerate(block.requests):
            if i and last == "absent":
                break
            ledger.reserve(key, input_bytes=512, max_tokens=160)
            if i and last == "reserved":
                break
            assert ledger.dispatch(key, authorize=lambda: True)
            if i and last == "unknown":
                break
            ledger.settle(key, input_tokens=tokens if i else 125, output_tokens=11)
        return ledger.status()


async def test_verified_scores_survive_reopen_without_new_exposure(block):
    before = _meter(block)
    assert before["settled_without_receipt"] == 2
    with block.open() as ledger:
        result = await block.recover(ledger)
        assert result == {"planned": 2, "verified": 2, "missing": 0}
        state = ledger.status()
        assert state["complete"] and state["passed"] == state["limited"] == 1
        assert state["dispatched"] == 2 and state["exposures"] == 1
        assert state["reserved_fen"] == before["reserved_fen"] == 4
        assert str(block.session.execute.await_args_list[0].args[0]) == "SET TRANSACTION READ ONLY"
        sql = str(block.session.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
        for field in ("experiment_spec_hash", "dataset_content_hash", "created_by", "build_sha"):
            assert field in sql
        assert "evaluation_dataset_items.input" not in sql
    with block.open() as reopened:
        assert await block.recover(reopened, read_attempt=reopened.read_attempt) == result
        assert reopened.score(block.requests[1], passed=True, limited=False) is True
        with pytest.raises(ValueError):
            reopened.score(block.requests[1], passed=False, limited=False)
        assert reopened.status() == state


@pytest.mark.parametrize(
    "change",
    [
        "source",
        "subject",
        "run",
        "request",
        "verdict",
        "digest",
        "variant",
        "tokens",
        "incomplete",
        "uncommitted",
        "borrowed",
        "actor",
        "commit_failure",
    ],
)
async def test_conflict_writes_no_partial_score(block, change):
    before = _meter(block, tokens=126 if change == "tokens" else 125)
    row, receipt = block.rows[1], block.receipts[1]
    obs = row.observation
    if change == "source":
        obs["field_sources"]["proposed_action"] = "model"
    elif change in ("subject", "run", "request", "verdict"):
        field = {
            "subject": "subject",
            "run": "run_id",
            "request": "request_hash",
            "verdict": "passed",
        }[change]
        receipt[field] = False if change == "verdict" else digest("other")
        # Even a matching digest cannot authorize an alien scope or self-reported score.
        obs["result_digest"] = digest(receipt)
    elif change == "digest":
        obs["result_digest"] = digest("forged")
    elif change == "variant":
        row.variant_hash = digest("other")
    elif change == "incomplete":
        obs["aggregate_billing_complete"] = False
    elif change == "uncommitted":
        row.completed_at = None
    elif change == "borrowed":
        block.session.in_transaction.return_value = True
    elif change == "actor":
        org = block.context.organization
        other = org.principal.model_copy(update={"user_id": str(uuid4())})
        block.access.return_value.context = block.context.model_copy(
            update={"organization": org.model_copy(update={"principal": other})}
        )
    elif change == "commit_failure":
        block.session.begin.return_value.__aexit__.side_effect = RuntimeError("commit failed")
    with block.open() as ledger:
        with pytest.raises(RuntimeError if change == "commit_failure" else ValueError):
            await block.recover(ledger)
        assert ledger.status() == before


@pytest.mark.parametrize("conflict_index", [0, 1], ids=["first", "last"])
async def test_bridge_propagates_existing_score_conflict_without_overwrite(block, conflict_index):
    _meter(block)
    with block.open() as ledger:
        assert ledger.score(block.requests[conflict_index], passed=False, limited=False) is True
        before = ledger.status()
    with block.open() as ledger:
        with pytest.raises(ValueError, match="Frozen block accounting mismatch"):
            await block.recover(ledger)
        assert ledger.status() == before


async def test_foreign_meter_and_fabricated_attempt_reader_rejected(block):
    before = _meter(block)
    with block.open() as ledger, block.open("foreign") as foreign:
        forged = MagicMock(return_value={"status": "SETTLED_ESTIMATE"})
        for reader in (foreign.read_attempt, forged):
            with pytest.raises(ValueError):
                await block.recover(ledger, read_attempt=reader)
        forged.assert_not_called()
        assert ledger.status() == before


@pytest.mark.parametrize("missing", ["absent", "reserved", "unknown", "receipt", "key", "running"])
async def test_missing_or_unknown_stays_unscored_on_repeated_recovery(block, missing):
    before = _meter(block, last=missing)
    if missing == "receipt":
        block.receipts.pop()
    elif missing == "key":
        block.ids.pop(block.rows[1].id)
    elif missing == "running":
        block.rows[1].status = "RUNNING"
        block.rows[1].completed_at = None
    for _ in range(2):
        with block.open() as ledger:
            assert await block.recover(ledger) == {"planned": 2, "verified": 1, "missing": 1}
            state = ledger.status()
            assert state["limited"] == 1 and state["passed"] == state["failed"] == 0
            assert not state["complete"]
            for key in (
                "reserved_fen",
                "sent_unknown",
                "reserved_unsent",
                "dispatched",
                "exposures",
            ):
                assert state[key] == before[key]
            assert state["settled_without_receipt"] == before["settled_without_receipt"] - 1
