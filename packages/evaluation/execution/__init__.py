"""Case execution contracts and sandbox-aware driver selection."""

from packages.evaluation.execution.contracts import (
    CaseExecutionDriver,
    CaseExecutionObservation,
    PreparedCaseExecution,
)
from packages.evaluation.execution.router import (
    EVALUATION_SANDBOX_REQUIRED,
    INTERACTIVE_CATEGORY,
    MULTI_STEP_CATEGORY,
    PREFIX_REGRESSION_CATEGORY,
    SUPPORT_FIXTURE_REF,
    EvaluationDriverRouter,
    require_interactive_sandbox,
    require_sandbox_workspace,
)

__all__ = [
    "CaseExecutionDriver",
    "CaseExecutionObservation",
    "EVALUATION_SANDBOX_REQUIRED",
    "EvaluationDriverRouter",
    "INTERACTIVE_CATEGORY",
    "MULTI_STEP_CATEGORY",
    "PREFIX_REGRESSION_CATEGORY",
    "PreparedCaseExecution",
    "SUPPORT_FIXTURE_REF",
    "require_interactive_sandbox",
    "require_sandbox_workspace",
]
