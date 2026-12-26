"""Recover scores for committed, single-answer native CTX evidence slots only.

The trusted launcher supplies one frozen block and its original dispatch keys.
Only the scoring BlockLedger supplies attempts (ctx48_recovery schema).
Never derive keys from model output, receipt order or a regenerated Scope.
The ledger must atomically require settlement and reject conflicting scores
on score(), including concurrent/sealed writes. No exposure or dispatch API.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from packages.control_plane.models import User
from packages.control_plane.services import TenantService
from packages.core.workspace_rls import workspace_scope
from packages.evaluation.models import EvaluationDatasetItem as Item
from packages.evaluation.models import EvaluationExperiment as Experiment
from packages.evaluation.models import EvaluationExperimentCaseResult as Case
from packages.evaluation.models import EvaluationExperimentRun as Run
from packages.evaluation.models import EvaluationExperimentVariant as Variant
from packages.evaluation.reproducibility import case_execution_key
from scripts.ctx43_audit import _verify
from scripts.ctx43_panel import digest

_DRIVERS = {f"ctx{n}-evidence-v1": f"ctx{n}-1" for n in range(44, 51)}


@dataclass(frozen=True, slots=True)
class FrozenSlot:
    case_id: UUID
    ordinal: int
    arm: str
    rep: int
    variant_hash: str
    input_hash: str


def _require(ok):
    if not ok:
        raise ValueError("Inconsistent native score binding")


async def _committed(factory, context, run_id, spec_hash, slots):
    """Reject borrowed transactions, including sessions bound to a caller's connection."""
    workspace, actor = UUID(context.workspace_id), UUID(context.user_id or "")
    with workspace_scope(context):
        async with factory() as session:
            _require(
                isinstance(session.bind, AsyncEngine)
                and session.bind.dialect.name == "postgresql"
                and not session.in_transaction()
            )
            async with session.begin():
                await session.execute(text("SET TRANSACTION READ ONLY"))
                live = (
                    await TenantService().get_workspace_access(
                        session, principal=context.organization.principal, workspace_id=workspace
                    )
                ).context
                _require(
                    live.user_id == context.user_id
                    and live.workspace_id == context.workspace_id
                    and live.organization.organization_id == context.organization.organization_id
                    and {"evaluation_manage", "evaluation_run"}
                    <= live.permissions & context.permissions
                )
                # Only identities and the runner's committed projection. No item
                # input, expected answer, holdout reader or exposure registration.
                stmt = (
                    select(
                        Case.id,
                        Case.status,
                        Case.failure_code,
                        Case.completed_at,
                        Case.case_execution_key,
                        Case.experiment_variant_id,
                        Case.dataset_item_id,
                        Case.repetition_index,
                        Case.observation,
                        Case.input_tokens,
                        Case.output_tokens,
                        Case.cached_tokens,
                        Case.total_tokens,
                        Case.cost_currency,
                        Case.cost_amount,
                        Variant.label,
                        Variant.variant_hash,
                        Variant.variant_metadata["protocol"].astext.label("protocol"),
                        Item.ordinal,
                    )
                    .select_from(Case)
                    .join(Run, Run.id == Case.experiment_run_id)
                    .join(Experiment, Experiment.id == Run.experiment_id)
                    .join(User, User.id == Run.created_by)
                    .join(Variant, Variant.id == Case.experiment_variant_id)
                    .join(Item, Item.id == Case.dataset_item_id)
                    .where(
                        Run.id == run_id,
                        Run.workspace_id == workspace,
                        Run.created_by == actor,
                        User.is_active.is_(True),
                        Run.experiment_spec_hash == spec_hash,
                        Run.external_execution.is_(None),
                        Run.split == "HOLDOUT",
                        Run.purpose == "HOLDOUT_VALIDATION",
                        Run.evidence_level == "REAL_PROVIDER",
                        Experiment.workspace_id == workspace,
                        Experiment.status == "READY",
                        Experiment.spec_hash == spec_hash,
                        Experiment.build_sha == Run.git_commit,
                        Experiment.dataset_version_id == Run.dataset_version_id,
                        Experiment.dataset_content_hash == Run.dataset_hash,
                        Experiment.repetitions == Run.repetitions,
                        Experiment.evidence_level == Run.evidence_level,
                        Experiment.split == Run.split,
                        Experiment.purpose == Run.purpose,
                        Case.workspace_id == workspace,
                        Case.repetition_index < Run.repetitions,
                        Case.id.in_(tuple(slots)),
                        Variant.workspace_id == workspace,
                        Variant.experiment_id == Run.experiment_id,
                        Variant.variant_metadata["scorer"].astext == "ctx43_trial",
                        Item.workspace_id == workspace,
                        Item.dataset_version_id == Run.dataset_version_id,
                        Item.split == Run.split,
                        Item.category == "PREFIX_REGRESSION",
                    )
                )
                rows = (await session.execute(stmt)).all()
                _require(len(rows) == len(slots))
    return rows


def _score(row, slot, run_id, subject, receipt, attempt, key):
    obs = row.observation
    _require(
        row.completed_at is not None
        and row.cost_currency == "CNY"
        and row.total_tokens == row.input_tokens + row.output_tokens
        and row.cached_tokens == receipt["cached_tokens"]
        and obs["variant_hash"] == slot.variant_hash
        and obs["input_hash"] == slot.input_hash
        and obs["category"] == "PREFIX_REGRESSION"
        and row.protocol in _DRIVERS
        and obs["driver_version"] == _DRIVERS[row.protocol]
        and obs["field_sources"]["proposed_action"]
        == row.protocol.split("-")[0] + "_validated_proposal"
        and receipt["slot"] == str(slot.case_id)
        and receipt["arm"] == slot.arm
        and type(receipt["ordinal"]) is int
        and receipt["ordinal"] == slot.ordinal
        and type(receipt["rep"]) is int
        and receipt["rep"] == slot.rep
        and receipt["request_hash"] == attempt["request_hash"] == key
        and type(attempt["input_tokens"]) is type(attempt["output_tokens"]) is int
        and attempt["input_tokens"] == row.input_tokens
        and attempt["output_tokens"] == row.output_tokens
    )
    if row.protocol == "ctx50-evidence-v1" or "run_id" in receipt or "subject" in receipt:
        _require(receipt["run_id"] == str(run_id) and receipt["subject"] == subject)
    # Reuse native receipt digest, proposal/effect, attempt and exact cost checks.
    _verify(
        dict(
            status=row.status,
            code=row.failure_code,
            obs=obs,
            inputs=row.input_tokens,
            outputs=row.output_tokens,
            charge=str(row.cost_amount),
        ),
        receipt,
    )
    passed = obs["task_passed"]
    limited = receipt["usage"][0].get("limited", False)
    _require(type(limited) is bool and receipt.get("limited", limited) is limited)
    _require(not (limited and passed))
    return passed, limited


async def recover_scores(
    factory,
    context,
    *,
    run_id: UUID,
    spec_hash: str,
    plan,
    request_ids,
    receipts,
    ledger,
    read_attempt=None,
):
    """Join by case UUID, never by file position. Return anonymous coverage only.

    plan is a sequence of FrozenSlot. request_ids maps case UUID to the original
    request ID. receipts is an iterable of decoded driver rows. If explicitly
    supplied, read_attempt must be this ledger's bound method. Missing links
    remain unscored. Identical replays count as verified, not as new scores.
    Validate the entire block before the first idempotent write.
    """
    reader = ledger.read_attempt
    if read_attempt is not None:
        _require(
            read_attempt is reader
            or (
                getattr(read_attempt, "__self__", None) is ledger
                and getattr(read_attempt, "__func__", None) is not None
                and read_attempt.__func__ is getattr(reader, "__func__", None)
            )
        )
    _require(isinstance(run_id, UUID) and run_id.int)
    plan = tuple(plan)
    slots = {s.case_id: s for s in plan}
    _require(plan and len(slots) == len(plan) and re.fullmatch("[0-9a-f]{64}", spec_hash))
    _require(len({(s.ordinal, s.arm, s.rep) for s in plan}) == len(plan))
    for s in plan:
        _require(
            isinstance(s.case_id, UUID)
            and s.arm in ("baseline", "candidate")
            and type(s.ordinal) is int
            and s.ordinal >= 0
            and type(s.rep) is int
            and s.rep >= 0
            and all(re.fullmatch("[0-9a-f]{64}", h) for h in (s.variant_hash, s.input_hash))
        )
    ids = dict(request_ids)
    _require(ids.keys() <= slots.keys() and len(set(ids.values())) == len(ids))
    _require(all(type(v) is str and v.strip() for v in ids.values()))
    rows = await _committed(factory, context, run_id, spec_hash, slots)
    subject = digest([context.workspace_id, context.user_id, str(run_id)])
    private = {}
    for receipt in receipts:
        sid = UUID(receipt["slot"])
        _require(sid in slots and sid not in private)
        private[sid] = receipt
    verified = []
    for row in rows:
        slot = slots[row.id]
        _require(
            (row.ordinal, row.label, row.repetition_index, row.variant_hash)
            == (slot.ordinal, slot.arm, slot.rep, slot.variant_hash)
            and row.case_execution_key
            == case_execution_key(run_id, row.experiment_variant_id, row.dataset_item_id, slot.rep)
        )
        if row.status != "SUCCEEDED" or row.id not in ids or row.id not in private:
            continue
        request_id = ids[row.id]
        key = sha256(request_id.encode()).hexdigest()
        _require(private[row.id].get("request_hash") == key)
        attempt = reader(key)
        if attempt is None:
            continue
        _require(attempt["request_hash"] == key)
        if attempt["status"] == "RESERVED_OR_UNKNOWN":
            continue
        _require(attempt["status"] == "SETTLED_ESTIMATE")
        passed, limited = _score(row, slot, run_id, subject, private[row.id], attempt, key)
        verified.append((request_id, passed, limited))
    for request_id, passed, limited in verified:
        if ledger.score(request_id, passed=passed, limited=limited) is not True:
            raise ValueError("Score not acknowledged")
    return dict(planned=len(plan), verified=len(verified), missing=len(plan) - len(verified))
