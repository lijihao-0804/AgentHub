"""Pure DEV planning for paired, scripted tool trials. No ledger or dispatch.

Only the driver supplies the policy, occupied balances and optional server
attestation. Dataset items cannot supply prices, increase caps, or grant tools.
The formal interactive protocol and support pilot remain independent.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from types import MappingProxyType
from typing import Literal

from packages.evaluation.case_budget_pricing import (
    BillingAttestation,
    conservative_case_attempt_maximum,
)
from packages.tools.contracts import ToolApprovalPolicy, ToolEffect

TOOL_TRIAL_BUDGET_VERSION = "tool-trial-budget-v1"
TRIAL_ENVIRONMENT_VERSION = "transaction-v1"
REFUND_ENVIRONMENT = "refund_synthetic"
REFUND_PROTOCOL_VERSION = "refund-synthetic-v1"
EDUCATION_ENVIRONMENT = "education_synthetic"
EDUCATION_PROTOCOL_VERSION = "education-synthetic-v1"
RESEARCH_ENVIRONMENT = "research_synthetic"
RESEARCH_PROTOCOL_VERSION = "research-synthetic-v1"
_PROTOCOLS = MappingProxyType(
    {
        REFUND_ENVIRONMENT: REFUND_PROTOCOL_VERSION,
        EDUCATION_ENVIRONMENT: EDUCATION_PROTOCOL_VERSION,
        RESEARCH_ENVIRONMENT: RESEARCH_PROTOCOL_VERSION,
    }
)
SYNTHETIC_MODEL = "synthetic-tool-v1"
PRICED_MODEL = "deepseek-v4.1-flash-1214"
TRIAL_TOOL_POLICY = MappingProxyType(
    {
        "lookup": (ToolEffect.READ, ToolApprovalPolicy.NEVER),
        "execute": (ToolEffect.WRITE, ToolApprovalPolicy.ALWAYS),
        "reconcile": (ToolEffect.READ, ToolApprovalPolicy.NEVER),
    }
)
TRIAL_OPERATIONS = frozenset(TRIAL_TOOL_POLICY)

# Preserve the original single-domain imports.
REFUND_ENVIRONMENT_VERSION = TRIAL_ENVIRONMENT_VERSION
REFUND_TOOL_POLICY = TRIAL_TOOL_POLICY
REFUND_OPERATIONS = TRIAL_OPERATIONS

# Keep the domain independent of the script adapter. Tests check parity.
_MAX_INPUT = 8192
_MAX_OUTPUT = 3072
_SCRIPT_REQUESTS = 850
_RESERVE_FEN = 5
_SCRIPT_FEN = _SCRIPT_REQUESTS * _RESERVE_FEN
_TOTAL_FEN = 5000
_TURNS = 5
_ARMS = 2


class ToolTrialBudgetError(ValueError):
    def __init__(self, reason: str) -> None:
        self.code = f"TOOL_TRIAL_{reason}"
        super().__init__(self.code)


@dataclass(frozen=True, slots=True)
class ToolTrialBudget:
    """Worst-case holds, including hypothetical holds for local simulations."""

    model: str
    requests_per_turn: tuple[int, ...]
    max_input_tokens: int
    max_output_tokens: int
    pairs: int
    extra_requests: int
    used_requests: int
    other_fen: int
    max_request_cost_cny: Decimal | None
    basis_identity: str | None
    budget_version: str = TOOL_TRIAL_BUDGET_VERSION
    environment_refs: frozenset[str] = frozenset({REFUND_ENVIRONMENT})
    environment_version: str = TRIAL_ENVIRONMENT_VERSION
    operations: frozenset[str] = TRIAL_OPERATIONS

    @property
    def protocol_versions(self) -> Mapping[str, str]:
        return MappingProxyType({ref: _PROTOCOLS[ref] for ref in sorted(self.environment_refs)})

    @property
    def environment_ref(self) -> str | None:
        return next(iter(self.environment_refs)) if len(self.environment_refs) == 1 else None

    @property
    def protocol_version(self) -> str | None:
        ref = self.environment_ref
        return _PROTOCOLS[ref] if ref is not None else None

    @property
    def mode(self) -> Literal["LOCAL_SIMULATION", "PRICED_CANDIDATE"]:
        return "LOCAL_SIMULATION" if self.basis_identity is None else "PRICED_CANDIDATE"

    @property
    def dispatch_authorized(self) -> Literal[False]:
        return False

    @property
    def max_requests_per_episode(self) -> int:
        return sum(self.requests_per_turn)

    @property
    def max_requests(self) -> int:
        return self.pairs * _ARMS * self.max_requests_per_episode + self.extra_requests

    @property
    def reserved_fen(self) -> int:
        return self.max_requests * _RESERVE_FEN

    @property
    def script_requests(self) -> int:
        return self.used_requests + self.max_requests

    @property
    def script_reserved_fen(self) -> int:
        return self.script_requests * _RESERVE_FEN

    @property
    def total_reserved_fen(self) -> int:
        return self.script_reserved_fen + self.other_fen


def _quote(
    model: str,
    proof: BillingAttestation | None,
    max_input: int,
    max_output: int,
    episode_requests: int,
) -> tuple[Decimal | None, str | None]:
    if model == SYNTHETIC_MODEL and proof is None:
        return None, None
    if model != PRICED_MODEL or not isinstance(proof, BillingAttestation):
        raise ToolTrialBudgetError("MODEL_OR_PRICE_UNSUPPORTED")
    evidence = proof.request_evidence
    if (
        proof.route.model != model
        or proof.route.provider != "openai-compatible"
        or (proof.valid_until is not None and proof.valid_until <= datetime.now(UTC))
        or not evidence.supports_local_function_tools
        or evidence.max_attempts_per_episode != episode_requests
        or evidence.max_billable_input_tokens != max_input
        or evidence.max_billable_output_tokens != max_output
        or not proof.input_price_per_1m
        or not proof.output_price_per_1m
    ):
        raise ToolTrialBudgetError("PRICE_EVIDENCE_MISMATCH")
    # Include the more expensive cached/uncached rate and round upwards once.
    with localcontext(prec=28):
        amount = conservative_case_attempt_maximum(proof)
        if amount is None or amount * 100 > _RESERVE_FEN:
            raise ToolTrialBudgetError("PRICE_LIMIT")
    return amount, proof.basis_identity


def admit_tool_trial(
    *,
    environment_ref: str,
    protocol_version: str,
    operations: tuple[str, ...] | list[str] | set[str] | frozenset[str],
    **kwargs,
) -> ToolTrialBudget:
    """Validate the explicit single-domain contract before applying shared limits."""
    if (
        type(environment_ref) is not str
        or type(protocol_version) is not str
        or _PROTOCOLS.get(environment_ref) != protocol_version
    ):
        raise ToolTrialBudgetError("UNSUPPORTED_CONTRACT")
    if (
        type(operations) not in (tuple, list, set, frozenset)
        or len(operations) != len(TRIAL_OPERATIONS)
        or any(type(op) is not str for op in operations)
        or frozenset(operations) != TRIAL_OPERATIONS
    ):
        raise ToolTrialBudgetError("UNSUPPORTED_OPERATIONS")
    return admit_mixed_trial(frozenset({environment_ref}), **kwargs)


def admit_mixed_trial(
    environment_refs: frozenset[str],
    *,
    environment_version: str = TRIAL_ENVIRONMENT_VERSION,
    model: str,
    requests_per_turn: int | tuple[int, ...] | list[int],
    turns: int = _TURNS,
    arms: int = _ARMS,
    retries: int = 0,
    pairs: int = 1,
    extra_requests: int = 0,
    used_requests: int = 0,
    other_fen: int = 0,
    max_input_tokens: int = _MAX_INPUT,
    max_output_tokens: int = _MAX_OUTPUT,
    attestation: BillingAttestation | None = None,
) -> ToolTrialBudget:
    """Check one frozen plan. All environments share one budget and schedule.

    Count pairs across the entire experiment, including repeats, with both
    arms per pair. Include independent new calls in extra_requests, and
    every earlier script reservation (even unknown) in used_requests.
    other_fen covers occupied funds outside the shared script ledger.
    No candidate replaces live proof checks, reservation or a dispatch fence.
    """
    if (
        type(environment_refs) is not frozenset
        or not environment_refs
        or any(type(ref) is not str or ref not in _PROTOCOLS for ref in environment_refs)
        or type(environment_version) is not str
        or environment_version != TRIAL_ENVIRONMENT_VERSION
        or type(model) is not str
    ):
        raise ToolTrialBudgetError("UNSUPPORTED_CONTRACT")
    schedule = (
        tuple(requests_per_turn)
        if type(requests_per_turn) in (tuple, list)
        else (requests_per_turn,) * _TURNS
    )
    if (
        any(type(x) is not int for x in (turns, arms, retries))
        or (turns, arms, retries) != (_TURNS, _ARMS, 0)
        or len(schedule) != _TURNS
        or any(type(n) is not int or n not in (1, 2) for n in schedule)
    ):
        raise ToolTrialBudgetError("INVALID_SCHEDULE")
    if (
        any(type(n) is not int or n < 0 for n in (pairs, extra_requests, used_requests, other_fen))
        or pairs == 0
        or type(max_input_tokens) is not int
        or not 1 <= max_input_tokens <= _MAX_INPUT
        or type(max_output_tokens) is not int
        or not 1 <= max_output_tokens <= _MAX_OUTPUT
    ):
        raise ToolTrialBudgetError("INVALID_BOUND")
    amount, basis = _quote(model, attestation, max_input_tokens, max_output_tokens, sum(schedule))
    budget = ToolTrialBudget(
        environment_refs=environment_refs,
        model=model,
        requests_per_turn=schedule,
        max_input_tokens=max_input_tokens,
        max_output_tokens=max_output_tokens,
        pairs=pairs,
        extra_requests=extra_requests,
        used_requests=used_requests,
        other_fen=other_fen,
        max_request_cost_cny=amount,
        basis_identity=basis,
    )
    if budget.script_requests > _SCRIPT_REQUESTS or budget.script_reserved_fen > _SCRIPT_FEN:
        raise ToolTrialBudgetError("SCRIPT_LIMIT")
    if budget.total_reserved_fen > _TOTAL_FEN:
        raise ToolTrialBudgetError("TOTAL_LIMIT")
    return budget
