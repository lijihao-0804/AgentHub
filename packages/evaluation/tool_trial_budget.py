"""Pure DEV planning for paired, scripted tool trials. No ledger or dispatch.

Only the driver supplies the policy, occupied balances and optional server
attestation. Dataset items cannot supply prices, increase caps, or grant tools.
The formal interactive protocol and support pilot remain independent.
"""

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
REFUND_ENVIRONMENT = "refund_synthetic"
REFUND_ENVIRONMENT_VERSION = "transaction-v1"
REFUND_PROTOCOL_VERSION = "refund-synthetic-v1"
SYNTHETIC_MODEL = "synthetic-tool-v1"
PRICED_MODEL = "deepseek-v4.1-flash-1214"
REFUND_TOOL_POLICY = MappingProxyType(
    {
        "lookup": (ToolEffect.READ, ToolApprovalPolicy.NEVER),
        "execute": (ToolEffect.WRITE, ToolApprovalPolicy.ALWAYS),
        "reconcile": (ToolEffect.READ, ToolApprovalPolicy.NEVER),
    }
)
REFUND_OPERATIONS = frozenset(REFUND_TOOL_POLICY)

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
    environment_ref: str = REFUND_ENVIRONMENT
    environment_version: str = REFUND_ENVIRONMENT_VERSION
    protocol_version: str = REFUND_PROTOCOL_VERSION
    operations: frozenset[str] = REFUND_OPERATIONS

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
    environment_version: str = REFUND_ENVIRONMENT_VERSION,
    protocol_version: str,
    model: str,
    operations: tuple[str, ...] | list[str] | set[str] | frozenset[str],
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
    """Check one frozen plan. Each pair includes both arms once.

    Include repeats in pairs, independent new calls in extra_requests, and
    every earlier script reservation (even unknown) in used_requests.
    other_fen covers occupied funds outside the shared script ledger.
    No candidate replaces live proof checks, reservation or a dispatch fence.
    """
    if (
        type(environment_ref) is not str
        or environment_ref != REFUND_ENVIRONMENT
        or type(environment_version) is not str
        or environment_version != REFUND_ENVIRONMENT_VERSION
        or type(protocol_version) is not str
        or protocol_version != REFUND_PROTOCOL_VERSION
        or type(model) is not str
    ):
        raise ToolTrialBudgetError("UNSUPPORTED_CONTRACT")
    if (
        type(operations) not in (tuple, list, set, frozenset)
        or len(operations) != len(REFUND_OPERATIONS)
        or any(type(op) is not str for op in operations)
        or frozenset(operations) != REFUND_OPERATIONS
    ):
        raise ToolTrialBudgetError("UNSUPPORTED_OPERATIONS")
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
