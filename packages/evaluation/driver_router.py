"""Compatibility exports for packages.evaluation.execution.router."""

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
    "EVALUATION_SANDBOX_REQUIRED",
    "EvaluationDriverRouter",
    "INTERACTIVE_CATEGORY",
    "MULTI_STEP_CATEGORY",
    "PREFIX_REGRESSION_CATEGORY",
    "SUPPORT_FIXTURE_REF",
    "require_interactive_sandbox",
    "require_sandbox_workspace",
]
