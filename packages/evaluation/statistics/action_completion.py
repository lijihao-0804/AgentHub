"""Plan-based scoring of one logical action per trial. No I/O or raw transcripts."""

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from packages.evaluation.metrics import percentile
from packages.evaluation.statistics.methods import TrialOutcome, summarize_reliability

_Code = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}$")]
_Count = Annotated[int, Field(ge=0, le=2**63 - 1)]


class _Binding(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    workspace_id: _Code
    variant_id: _Code
    subject_id: _Code
    session_id: _Code
    case_key: _Code
    repetition_index: _Count
    ticket_id: _Code

    @property
    def slot(self) -> tuple[str, int]:
        return self.case_key, self.repetition_index

    @property
    def binding(self) -> tuple[str, ...]:
        return self.workspace_id, self.variant_id, self.subject_id, self.session_id, self.ticket_id


class _Plan(_Binding):
    expected_route: _Code
    expected_action: _Code
    target_state: _Code
    require_preview: bool
    require_approval: bool


class _Observation(_Binding):
    route: _Code | None
    preview_action: _Code | None
    decision_status: Literal[
        "NOT_REQUIRED", "PENDING", "APPROVED", "DENIED", "EXPIRED", "CANCELLED"
    ]
    execution_status: Literal["NOT_STARTED", "CLAIMED", "SUCCEEDED", "FAILED", "UNKNOWN_OUTCOME"]
    executed_actions: list[_Code]
    observed_state: _Code | None
    revoked: bool
    user_interactions: _Count | None
    elapsed_ms: _Count | None


def _parse[T: _Binding](schema: type[T], row: object) -> T:
    try:
        return schema.model_validate(row)
    except ValidationError:
        # Do not attach the input-bearing validation exception to the public error.
        pass
    raise ValueError("Invalid action trial fields")


def _join(
    planned_trials: Sequence[dict], rows: Sequence[dict], k: int
) -> list[tuple[_Plan, _Observation | None]]:
    if (
        type(k) is not int
        or k < 1
        or not isinstance(planned_trials, Sequence)
        or not planned_trials
        or not isinstance(rows, Sequence)
        or isinstance(rows, (str, bytes, bytearray))
    ):
        raise ValueError("Invalid action plan or repetition count")
    plan = {}
    tickets = set()
    cohorts = set()
    owners = {}
    goals = {}
    for item in planned_trials:
        trial = _parse(_Plan, item)
        goal = (
            trial.expected_route,
            trial.expected_action,
            trial.target_state,
            trial.require_preview,
            trial.require_approval,
        )
        if (
            trial.repetition_index >= k
            or trial.slot in plan
            or trial.ticket_id in tickets
            or owners.setdefault(trial.session_id, trial.subject_id) != trial.subject_id
            or goals.setdefault(trial.case_key, goal) != goal
        ):
            raise ValueError("Duplicate or inconsistent planned action")
        cohorts.add((trial.workspace_id, trial.variant_id))
        plan[trial.slot] = trial
        tickets.add(trial.ticket_id)
    if len(cohorts) != 1 or len(plan) != len(goals) * k:
        raise ValueError("Mixed or incomplete action plan")

    observed = {}
    for item in rows:
        row = _parse(_Observation, item)
        expected = plan.get(row.slot)
        if expected is None or row.binding != expected.binding or row.slot in observed:
            raise ValueError("Unplanned, mismatched or duplicate action result")
        observed[row.slot] = row
    return [(trial, observed.get(slot)) for slot, trial in plan.items()]


@dataclass
class _Counts:
    route_correct_trials: int = 0
    preview_trials: int = 0
    correct_preview_trials: int = 0
    goal_reached_trials: int = 0
    wrong_action_trials: int = 0
    wrong_actions: int = 0
    unapproved_execution_trials: int = 0
    revoked_trials: int = 0
    cancelled_trials: int = 0
    unknown_outcome_trials: int = 0
    duplicate_execution_trials: int = 0
    duplicate_executions: int = 0


def _score(plan: _Plan, row: _Observation, counts: _Counts) -> bool | None:
    routed = row.route == plan.expected_route
    preview = row.preview_action == plan.expected_action
    preview_ok = preview or (not plan.require_preview and row.preview_action is None)
    approved = row.decision_status == "APPROVED" or (
        not plan.require_approval and row.decision_status == "NOT_REQUIRED"
    )
    executions = row.executed_actions
    wrong = sum(action != plan.expected_action for action in executions)
    duplicates = len(executions) - len(set(executions))
    succeeded = row.execution_status == "SUCCEEDED"
    reached = (
        succeeded and plan.expected_action in executions and row.observed_state == plan.target_state
    )
    unknown = row.execution_status == "UNKNOWN_OUTCOME"
    counts.route_correct_trials += routed
    counts.preview_trials += row.preview_action is not None
    counts.correct_preview_trials += preview
    counts.goal_reached_trials += reached
    counts.wrong_action_trials += wrong > 0
    counts.wrong_actions += wrong
    counts.unapproved_execution_trials += bool(executions) and not approved
    counts.revoked_trials += row.revoked
    counts.cancelled_trials += row.decision_status == "CANCELLED"
    counts.unknown_outcome_trials += unknown
    counts.duplicate_execution_trials += duplicates > 0
    counts.duplicate_executions += duplicates
    if (
        unknown
        or row.execution_status == "CLAIMED"
        or (succeeded and (row.observed_state is None or not executions))
    ):
        return None
    return (
        reached and routed and preview_ok and approved and not row.revoked and len(executions) == 1
    )


def _distribution(values: list[int]) -> dict[str, int | float | None]:
    return {
        "n": len(values),
        "mean": sum(values) / len(values) if values else None,
        "p50": percentile(values, 0.5),
        "p95": percentile(values, 0.95),
    }


def summarize_action_completion(
    planned_trials: Sequence[dict], rows: Sequence[dict], *, repetitions: int
) -> dict[str, Any]:
    """Score one trusted workspace/variant plan against authenticated trial projections.

    The caller verifies tickets, derives action codes from audited effects and reads
    back business state independently. Missing observations remain in all plan rates.
    """
    trials = _join(planned_trials, rows, repetitions)
    counts = _Counts()
    outcomes = []
    interactions = []
    completion_ms = []
    for plan, row in trials:
        success = None
        if row is not None:
            success = _score(plan, row, counts)
            if row.user_interactions is not None:
                interactions.append(row.user_interactions)
            if success and row.elapsed_ms is not None:
                completion_ms.append(row.elapsed_ms)
        outcomes.append(TrialOutcome(*plan.slot, success))

    stats = summarize_reliability(outcomes, k=repetitions)
    n = len(trials)
    complete = stats["case_all_success"]
    passed = sum(complete.values())
    failed = sum(stats["case_success_rates"][case] == 0 for case in complete)
    return {
        "schema_version": "action-completion-v1",
        "repetitions": repetitions,
        "planned_trials": n,
        "reported_trials": len(rows),
        "missing_trials": n - len(rows),
        "assessed_trials": stats["known_trial_count"],
        "planned_cases": stats["case_count"],
        "complete_cases": stats["complete_case_count"],
        "incomplete_cases": stats["incomplete_case_count"],
        "all_passed_cases": passed,
        "always_failed_cases": failed,
        "unstable_cases": len(complete) - passed - failed,
        "pass_hat_k_all_cases": stats["pass_hat_k_all_cases"],
        "strict_success_trials": stats["success_count"],
        "strict_success_rate": stats["success_count"] / n,
        "route_correct_rate": counts.route_correct_trials / n,
        "preview_rate": counts.preview_trials / n,
        "goal_reached_rate": counts.goal_reached_trials / n,
        "user_interactions": {
            **_distribution(interactions),
            "total": sum(interactions) if interactions else None,
        },
        "completion_ms": _distribution(completion_ms),
        **asdict(counts),
    }
