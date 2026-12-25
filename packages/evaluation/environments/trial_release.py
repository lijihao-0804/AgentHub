"""Operator-only, single-task authority for a sealed business trial publication."""

import asyncio
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.environments import ENVIRONMENTS, business
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperiment,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
)

_DIGEST = re.compile("[0-9a-f]{64}")
_REFS = frozenset({business.REFUND, business.EDUCATION, business.RESEARCH})


def _fingerprints(inputs: list[dict]) -> frozenset[str]:
    if type(inputs) is not list or not inputs or any(type(row) is not dict for row in inputs):
        raise ValueError("TRIAL_RELEASE_INPUT_INVALID")
    for row in inputs:
        if type(row.get("environment_ref")) is not str:
            raise ValueError("TRIAL_RELEASE_INPUT_INVALID")
        business.validate_task(row)
    hashes = frozenset(map(canonical_json_hash, inputs))
    if len(hashes) != len(inputs) or {row["environment_ref"] for row in inputs} != _REFS:
        raise ValueError("TRIAL_RELEASE_INPUT_INVALID")
    return hashes


def _matches_arms(spec: dict, digest: str) -> bool:
    arms = spec.get("variants")
    return (
        isinstance(arms, list)
        and len(arms) == 2
        and all(
            isinstance(arm, dict)
            and isinstance(arm.get("variant_metadata"), dict)
            and arm["variant_metadata"].get("method_hash") == digest
            for arm in arms
        )
    )


@dataclass(slots=True)
class _Publication:
    owner: asyncio.Task
    pid: int
    inputs: frozenset[str]
    digest: str
    used: bool = False
    session: Session | None = None
    experiment: EvaluationExperiment | None = None
    queued: bool = False

    def current(self) -> bool:
        return (
            self.pid == os.getpid()
            and self.owner is asyncio.current_task()
            and _PUBLICATION.get() is self
        )

    def check_flush(self, session, flush_context, instances):
        # Only this publication's session, until the operator leaves the scope.
        # The native creator supplies only interactive rows to the freeze function.
        if not self.current():
            raise PermissionError("TRIAL_RELEASE_SCOPE_INVALID")
        for row in session.new:
            if isinstance(row, EvaluationExperiment):
                if self.experiment is not None or (row.purpose, row.split) != (
                    "HOLDOUT_VALIDATION",
                    "HOLDOUT",
                ):
                    raise PermissionError("TRIAL_RELEASE_SCOPE_INVALID")
                count = session.scalar(
                    select(func.count())
                    .select_from(EvaluationDatasetItem)
                    .where(
                        EvaluationDatasetItem.workspace_id == row.workspace_id,
                        EvaluationDatasetItem.dataset_version_id == row.dataset_version_id,
                        EvaluationDatasetItem.split == row.split,
                    )
                )
                if count != len(self.inputs):
                    raise PermissionError("TRIAL_RELEASE_INPUT_INVALID")
                self.experiment = row
            elif isinstance(row, EvaluationExperimentRun):
                experiment = self.experiment
                if (
                    self.queued
                    or experiment is None
                    or row.experiment_id != experiment.id
                    or row.workspace_id != experiment.workspace_id
                    or row.dataset_version_id != experiment.dataset_version_id
                    or (row.purpose, row.split) != (experiment.purpose, experiment.split)
                    or not _matches_arms(experiment.spec_json or {}, self.digest)
                ):
                    raise PermissionError("TRIAL_RELEASE_BINDING_INVALID")
                self.queued = True


_PUBLICATION: ContextVar[_Publication | None] = ContextVar("trial_publication", default=None)


@contextmanager
def authorize_publication(inputs: list[dict], *, manifest_hash: str) -> Iterator[None]:
    """Cover create_experiment through create_run inside the operator's savepoint."""
    owner = asyncio.current_task()
    if (
        owner is None
        or _PUBLICATION.get() is not None
        or type(manifest_hash) is not str
        or not _DIGEST.fullmatch(manifest_hash)
    ):
        raise ValueError("TRIAL_RELEASE_SCOPE_INVALID")
    grant = _Publication(owner, os.getpid(), _fingerprints(inputs), manifest_hash)
    token = _PUBLICATION.set(grant)
    try:
        yield
        if grant.session is not None and not grant.queued:
            raise PermissionError("TRIAL_RELEASE_INCOMPLETE")
    finally:
        grant.used = True
        _PUBLICATION.reset(token)
        if grant.session is not None:
            event.remove(grant.session, "before_flush", grant.check_flush)
            grant.session = grant.experiment = None


def consume_publication(session, inputs: list[dict]) -> bool:
    grant = _PUBLICATION.get()
    if grant is None:
        return False
    matches = False
    if not grant.used and grant.current():
        grant.used = True
        try:
            matches = _fingerprints(inputs) == grant.inputs
        except (TypeError, ValueError):
            pass
    if not matches:
        # A replaced batch (including all-support or empty) must not fall back
        # to the ordinary publication path inside this operator scope.
        raise AgentHubError(
            "INTERACTIVE_ENVIRONMENT_INVALID", "Invalid sealed trial publication.", 422
        )
    # The variants do not exist yet. Check their native frozen projection before
    # the run and exposure are flushed, without adding private manifest fields.
    sync = getattr(session, "sync_session", None)
    if isinstance(sync, Session):
        event.listen(sync, "before_flush", grant.check_flush)
        grant.session = sync
    return True


def sealed_case(run, item, bindings) -> bool:
    digest = business.active_release()
    if (
        run.purpose != "HOLDOUT_VALIDATION"
        or getattr(run, "split", None) != "HOLDOUT"
        or item.split != "HOLDOUT"
        or type(digest) is not str
        or not _DIGEST.fullmatch(digest)
        or item.input.get("environment_ref") not in _REFS
        or bindings != {ref: ENVIRONMENTS.binding(ref) for ref in _REFS}
    ):
        return False
    try:
        business.validate_task(item.input)
    except (TypeError, ValueError):
        return False
    return True


def require_frozen_release(spec, variant) -> None:
    digest = business.active_release()
    if (
        type(digest) is not str
        or not _DIGEST.fullmatch(digest)
        or not _matches_arms(spec, digest)
        or not isinstance(variant.variant_metadata, dict)
        or variant.variant_metadata.get("method_hash") != digest
    ):
        raise PermissionError("TRIAL_RELEASE_BINDING_INVALID")


async def bound_arms(session, identity, run, item) -> bool:
    """Check the exact two persisted variants against the live operator binding."""
    variant = EvaluationExperimentVariant
    rows = (
        await session.execute(
            select(variant.id, variant.variant_metadata).where(
                variant.workspace_id == run.workspace_id, variant.experiment_id == run.experiment_id
            )
        )
    ).all()
    grant = business.require_trial(identity, run.experiment_id, item.input).binding
    digest = business.active_release()
    return (
        digest is not None
        and digest == grant.release_hash
        and grant.repetitions == run.repetitions
        and len(rows) == 2
        and {arm for arm, _ in rows} == grant.variants
        and all(isinstance(meta, dict) and meta.get("method_hash") == digest for _, meta in rows)
    )
