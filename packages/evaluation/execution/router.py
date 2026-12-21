"""Route evaluation cases to the driver for their individual category."""

from __future__ import annotations

import inspect
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any
from uuid import UUID

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.environments import ENVIRONMENTS

if TYPE_CHECKING:
    from packages.evaluation.execution.contracts import PreparedCaseExecution
    from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity
    from packages.evaluation.models import (
        EvaluationDatasetItem,
        EvaluationExperimentRun,
        EvaluationExperimentVariant,
    )

INTERACTIVE_CATEGORY = "INTERACTIVE"
PREFIX_REGRESSION_CATEGORY = "PREFIX_REGRESSION"
MULTI_STEP_CATEGORY = "MULTI_STEP"
SUPPORT_FIXTURE_REF = "support_customer"
EVALUATION_SANDBOX_REQUIRED = "EVALUATION_SANDBOX_REQUIRED"


def require_interactive_sandbox(
    *,
    workspace_id: UUID | str,
    environment_ref: object,
    sandbox_workspace_ids: frozenset[UUID],
) -> None:
    """Reject interactive fixtures outside an explicitly assigned workspace."""

    try:
        parsed_workspace_id = (
            workspace_id if isinstance(workspace_id, UUID) else UUID(str(workspace_id))
        )
    except (AttributeError, TypeError, ValueError) as error:
        raise AgentHubError(
            EVALUATION_SANDBOX_REQUIRED,
            "Interactive evaluation requires an assigned sandbox workspace.",
            403,
        ) from error
    if parsed_workspace_id not in sandbox_workspace_ids:
        raise AgentHubError(
            EVALUATION_SANDBOX_REQUIRED,
            "Interactive evaluation requires an assigned sandbox workspace.",
            403,
        )
    if not ENVIRONMENTS.supports(environment_ref):
        raise AgentHubError(
            EVALUATION_SANDBOX_REQUIRED,
            "The requested interactive fixture is not registered.",
            403,
        )


def require_sandbox_workspace(
    *, workspace_id: UUID | str, sandbox_workspace_ids: frozenset[UUID]
) -> None:
    """Evaluation fixture writes must run in an assigned sandbox workspace."""
    try:
        parsed_workspace_id = (
            workspace_id if isinstance(workspace_id, UUID) else UUID(str(workspace_id))
        )
    except (AttributeError, TypeError, ValueError) as error:
        raise AgentHubError(
            EVALUATION_SANDBOX_REQUIRED,
            "Evaluation fixture writes require an assigned sandbox workspace.",
            403,
        ) from error
    if parsed_workspace_id not in sandbox_workspace_ids:
        raise AgentHubError(
            EVALUATION_SANDBOX_REQUIRED,
            "Evaluation fixture writes require an assigned sandbox workspace.",
            403,
        )


class EvaluationDriverRouter:
    """Select a driver from each case item without changing the run-level shape."""

    def __init__(
        self,
        *,
        interactive_driver: Any,
        runtime_driver: Any,
        sandbox_workspace_ids: Iterable[UUID],
        prefix_driver: Any = None,
        scenario_driver: Any = None,
    ) -> None:
        self.interactive_driver = interactive_driver
        self.runtime_driver = runtime_driver
        self.prefix_driver = prefix_driver
        self.scenario_driver = scenario_driver
        self.sandbox_workspace_ids = frozenset(sandbox_workspace_ids)

    async def preflight_case_budget(self, session, *, variant, item, evaluator_manifest):
        require_interactive_sandbox(
            workspace_id=variant.workspace_id,
            environment_ref=item.input.get("environment_ref"),
            sandbox_workspace_ids=self.sandbox_workspace_ids,
        )
        return await self.interactive_driver.preflight_case_budget(
            session, variant=variant, item=item, evaluator_manifest=evaluator_manifest
        )

    async def prepare(
        self,
        *,
        run: EvaluationExperimentRun,
        variant: EvaluationExperimentVariant,
        item: EvaluationDatasetItem,
        case_identity: CaseExecutionIdentity | None = None,
    ) -> PreparedCaseExecution:
        if item.category == PREFIX_REGRESSION_CATEGORY and self.prefix_driver is not None:
            return await self.prefix_driver.prepare(run=run, variant=variant, item=item)
        # A scripted multi-turn scenario needs its dedicated driver, not the
        # single-run agent runtime (which rejects scenario intent explicitly).
        if (
            item.category == MULTI_STEP_CATEGORY
            and isinstance(item.input, dict)
            and "scenario" in item.input
            and self.scenario_driver is not None
        ):
            if "case_identity" in inspect.signature(self.scenario_driver.prepare).parameters:
                return await self.scenario_driver.prepare(
                    run=run, variant=variant, item=item, case_identity=case_identity
                )
            return await self.scenario_driver.prepare(run=run, variant=variant, item=item)
        if item.category != INTERACTIVE_CATEGORY:
            if "case_identity" in inspect.signature(self.runtime_driver.prepare).parameters:
                return await self.runtime_driver.prepare(
                    run=run, variant=variant, item=item, case_identity=case_identity
                )
            return await self.runtime_driver.prepare(run=run, variant=variant, item=item)

        require_interactive_sandbox(
            workspace_id=run.workspace_id,
            environment_ref=item.input.get("environment_ref"),
            sandbox_workspace_ids=self.sandbox_workspace_ids,
        )
        return await self.interactive_driver.prepare(
            run=run,
            variant=variant,
            item=item,
            case_identity=case_identity,
        )


__all__ = [
    "EVALUATION_SANDBOX_REQUIRED",
    "EvaluationDriverRouter",
    "INTERACTIVE_CATEGORY",
    "PREFIX_REGRESSION_CATEGORY",
    "SUPPORT_FIXTURE_REF",
    "require_interactive_sandbox",
    "require_sandbox_workspace",
]
