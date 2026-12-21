"""M7 evaluation platform models, validation, and application services."""

from typing import TYPE_CHECKING

from packages.evaluation.build_identity import (
    BuildIdentityProvider,
    EnvironmentBuildIdentityProvider,
    StaticBuildIdentityProvider,
)
from packages.evaluation.models import (
    EvaluationCaseResultStatus,
    EvaluationDataset,
    EvaluationDatasetCategory,
    EvaluationDatasetItem,
    EvaluationDatasetSplit,
    EvaluationDatasetVersion,
    EvaluationDatasetVersionStatus,
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentComparison,
    EvaluationExperimentHoldoutExposure,
    EvaluationExperimentPurpose,
    EvaluationExperimentRun,
    EvaluationExperimentRunStatus,
    EvaluationExperimentStatus,
    EvaluationExperimentVariant,
    EvaluationMetricResult,
    EvaluationMetricSnapshot,
    PricingSnapshot,
)

if TYPE_CHECKING:
    from packages.evaluation.datasets import EvaluationDatasetService
    from packages.evaluation.experiments import ExperimentService
    from packages.evaluation.judge import (
        DEFAULT_ANSWER_QUALITY_RUBRIC,
        AnswerQualityJudge,
        AnswerQualityRubric,
        FrozenJudgeProfile,
        JudgeClient,
        JudgeRequest,
        ModelGatewayJudgeClient,
        freeze_judge_profile,
    )


def __getattr__(name: str):
    """Keep service imports out of contract and model initialization."""
    if name == "EvaluationDatasetService":
        from packages.evaluation.datasets import EvaluationDatasetService

        return EvaluationDatasetService
    if name == "ExperimentService":
        from packages.evaluation.experiments import ExperimentService

        return ExperimentService
    if name in {
        "DEFAULT_ANSWER_QUALITY_RUBRIC",
        "AnswerQualityJudge",
        "AnswerQualityRubric",
        "FrozenJudgeProfile",
        "JudgeClient",
        "JudgeRequest",
        "ModelGatewayJudgeClient",
        "freeze_judge_profile",
    }:
        from packages.evaluation import judge

        return getattr(judge, name)
    raise AttributeError(name)


__all__ = [
    "DEFAULT_ANSWER_QUALITY_RUBRIC",
    "AnswerQualityJudge",
    "AnswerQualityRubric",
    "FrozenJudgeProfile",
    "JudgeClient",
    "JudgeRequest",
    "ModelGatewayJudgeClient",
    "freeze_judge_profile",
    "EvaluationDataset",
    "EvaluationDatasetCategory",
    "EvaluationDatasetItem",
    "EvaluationDatasetService",
    "EvaluationDatasetSplit",
    "EvaluationDatasetVersion",
    "EvaluationDatasetVersionStatus",
    "ExperimentService",
    "BuildIdentityProvider",
    "EnvironmentBuildIdentityProvider",
    "StaticBuildIdentityProvider",
    "EvaluationExperiment",
    "EvaluationCaseResultStatus",
    "EvaluationExperimentCaseResult",
    "EvaluationExperimentHoldoutExposure",
    "EvaluationExperimentPurpose",
    "EvaluationExperimentRun",
    "EvaluationExperimentRunStatus",
    "EvaluationExperimentStatus",
    "EvaluationExperimentVariant",
    "EvaluationExperimentComparison",
    "EvaluationMetricResult",
    "EvaluationMetricSnapshot",
    "PricingSnapshot",
]
