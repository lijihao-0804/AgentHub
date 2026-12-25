"""Single-process, local operator pilot. This does not enable shared workers.

Each actual native completion reserves on the same EvaluationLedger, in DEV
and HOLDOUT. No separately spendable case account is opened. The local
projection is a budget estimate, never a provider invoice or an API grant.
"""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.evaluation.case_budget_pricing import (
    SUPPORTED_FEE_COVERAGE,
    BillingAttestation,
    FrozenProviderRoute,
    RequestAdmissibilityEvidence,
)
from packages.evaluation.models import PricingSnapshot
from packages.evaluation.reproducibility import pricing_snapshot_content_hash
from packages.evaluation.tool_trial_budget import PRICED_MODEL, ToolTrialBudget, admit_mixed_trial
from packages.model_gateway.contracts import AliyunDeepSeekRequestMode
from scripts.eval4_gateway import EvaluationLedger

_LOCAL = "native-text-e41-local-v1"


def price_pilot(
    workspace_id: UUID,
    route: FrozenProviderRoute,
    snapshot: PricingSnapshot,
    ledger: EvaluationLedger,
    *,
    refs,
    pairs: int,
):
    if (
        route.provider != "openai-compatible"
        or route.model != PRICED_MODEL
        or not re.fullmatch(
            r"https://ws-[a-z0-9]+\.cn-beijing\.maas\.aliyuncs\.com/compatible-mode/v1",
            route.base_url or "",
        )
        or snapshot.provider != route.provider
        or snapshot.model != route.model
        or snapshot.workspace_id != workspace_id
        or snapshot.content_hash != pricing_snapshot_content_hash(snapshot)
        or snapshot.currency != "CNY"
        or snapshot.input_price_per_1m != Decimal(2)
        or snapshot.output_price_per_1m != Decimal(8)
        or snapshot.cached_input_price_per_1m is not None
    ):
        raise ValueError("Pilot frozen price or endpoint mismatch")
    # Operator-owned local functions are executed after the text response.
    # There are no provider-side functions, paid retrieval, or image inputs.
    evidence = RequestAdmissibilityEvidence(
        max_billable_input_tokens=8192,
        max_billable_output_tokens=512,
        fee_coverage=SUPPORTED_FEE_COVERAGE,
        request_mode=AliyunDeepSeekRequestMode.NON_THINKING,
        input_upper_bound_validator_id=_LOCAL,
        supports_local_function_tools=True,
        max_attempts_per_episode=5,
    )
    quote = BillingAttestation(
        identity=_LOCAL,
        workspace_id=workspace_id,
        route=route,
        pricing_snapshot_id=snapshot.id,
        pricing_snapshot_hash=snapshot.content_hash,
        currency=snapshot.currency,
        input_price_per_1m=snapshot.input_price_per_1m,
        output_price_per_1m=snapshot.output_price_per_1m,
        cached_input_price_per_1m=None,
        request_evidence=evidence,
        valid_until=datetime.now(UTC) + timedelta(minutes=55),
    )
    budget = admit_mixed_trial(
        frozenset(refs),
        model=PRICED_MODEL,
        requests_per_turn=1,
        pairs=pairs,
        used_requests=ledger.occupied(),
        max_output_tokens=512,
        attestation=quote,
    )
    return budget, quote


def validate_request(data: dict, prompt: str, message: str):
    """The same small text envelope is admitted before reserving each physical call."""
    size = len(json.dumps(data, ensure_ascii=False, allow_nan=False).encode())
    if (
        not 1 <= size <= 6000
        or data.get("model") != PRICED_MODEL
        or data.get("enable_thinking") is not False
        or data.get("stream", False) is not False
        or data.get("temperature") != 0
        or data.get("max_tokens", data.get("max_completion_tokens")) != 512
        or set(data)
        - {
            "model",
            "messages",
            "enable_thinking",
            "temperature",
            "stream",
            "max_tokens",
            "max_completion_tokens",
        }
    ):
        raise ValueError("Unsupported pilot request")
    messages = data["messages"]
    if not messages or not all(
        set(m) == {"role", "content"}
        and m["role"] in {"system", "user", "assistant"}
        and type(m["content"]) is str
        for m in messages
    ):
        raise ValueError("Only ordinary text is admissible")
    if not any(prompt in m["content"] for m in messages if m["role"] == "system"):
        raise ValueError("System prompt drift")
    if messages[-1]["role"] != "user":
        raise ValueError("Unexpected final role")
    user = json.loads(messages[-1]["content"])
    if (
        set(user) != {"message", "state"}
        or user["message"] != message
        or set(user["state"]) - {"order", "version", "amount", "approval", "last_result", "sources"}
    ):
        raise ValueError("Unexpected user projection")
    return size


@dataclass(frozen=True, slots=True)
class Pilot:
    run_id: UUID
    workspace_id: UUID
    budget: ToolTrialBudget
    quote: BillingAttestation
    ledger: EvaluationLedger
    repetitions: int
    # Item ordered by ordinal, arms named exactly as published.
    items: tuple[UUID, ...]
    variants: tuple[UUID, UUID]

    def reserve(
        self,
        *,
        slot: tuple[int, int, int, int],
        endpoint: str,
        data: dict,
        prompt: str,
        message: str,
    ) -> str:
        item, arm, repeat, turn = slot
        q = self.quote
        if (
            not all(type(v) is int for v in slot)
            or not 0 <= item < len(self.items)
            or arm not in (0, 1)
            or not 0 <= repeat < self.repetitions
            or not 0 <= turn < 5
            or self.repetitions not in (1, 3)
            or len(set(self.items)) != len(self.items)
            or len(set(self.variants)) != 2
            or len(self.variants) != 2
            or self.budget.pairs != self.repetitions * len(self.items)
            or self.workspace_id != q.workspace_id
            or self.budget.basis_identity != q.basis_identity
            or q.route.base_url != endpoint
            or q.valid_until is None
            or datetime.now(UTC) >= q.valid_until
            or q.request_evidence.input_upper_bound_validator_id != _LOCAL
            or self.ledger.occupied() >= self.budget.script_requests
        ):
            raise ValueError("Pilot attempt not admitted")
        size = validate_request(data, prompt, message)
        attempt = digest(
            [
                str(self.workspace_id),
                str(self.run_id),
                str(self.items[item]),
                str(self.variants[arm]),
                repeat,
                turn,
            ]
        )
        self.ledger.reserve(attempt, input_bytes=size, max_tokens=512)
        return attempt
