"""Frozen pricing-chain contracts for formal experiment accounting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, DecimalException, localcontext
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.evaluation import reproducibility as reproducibility_module
from packages.evaluation.models import PricingSnapshot
from packages.model_gateway.contracts import ResolvedModelExecutionPlan

FALLBACK_PRICING_REQUEST_KEY = "fallback_pricing_snapshot_ids"
FROZEN_PRICING_CHAIN_KEY = "evaluation_pricing_snapshot_chain"
PRICING_CHAIN_SCHEMA_VERSION = 1


class PricingChainError(ValueError):
    """A frozen pricing chain is missing, malformed, or no longer reproducible."""


@dataclass(frozen=True, slots=True)
class ModelCallAttempt:
    """One dispatched model call whose cost must be attributable."""

    source: str | None
    provider: str | None
    model: str | None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_tokens: int | None = None
    attempt_status: str | None = None
    cost_status: str | None = None

    def projection(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "provider": self.provider,
            "model": self.model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "cached_tokens": self.cached_tokens,
            "attempt_status": self.attempt_status,
            "cost_status": self.cost_status,
        }


@dataclass(frozen=True, slots=True)
class PricingComputation:
    amount: Decimal | None
    currency: str | None
    unavailable_reason: str | None = None
    native_subtotals: tuple[tuple[str, Decimal], ...] = ()


def resolve_case_pricing(
    *,
    model_plan: ResolvedModelExecutionPlan,
    snapshots: Sequence[PricingSnapshot],
    model_attempts: Sequence[ModelCallAttempt],
    model_attempts_complete: bool,
    aggregate_billing_complete: bool,
    input_tokens: int | None,
    output_tokens: int | None,
    cached_tokens: int | None,
) -> PricingComputation:
    """Choose the only accounting proof available for one case.

    Aggregate usage is accepted only for one frozen primary model with one
    permitted attempt. A successful MODEL step cannot prove that failed retries
    were not billed, and a scenario aggregate can span several Runs.
    """

    if model_plan.retry_policy.max_attempts > 1 and (
        not model_attempts or aggregate_billing_complete or model_attempts_complete
    ):
        return PricingComputation(None, None, "RETRY_ATTEMPTS_UNPROVEN")
    if model_attempts:
        if not model_attempts_complete:
            return PricingComputation(None, None, "ATTEMPT_COLLECTION_INCOMPLETE")
        return price_model_attempts(
            model_attempts,
            model_plan,
            snapshots,
            collection_complete=True,
        )
    if (
        len(model_plan.chain) == 1
        and model_plan.retry_policy.max_attempts == 1
        and aggregate_billing_complete
    ):
        return price_aggregate_usage(
            snapshots[0],
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
        )
    if not aggregate_billing_complete:
        return PricingComputation(None, None, "AGGREGATE_BILLING_INCOMPLETE")
    return PricingComputation(None, None, "MODEL_ATTEMPTS_MISSING")


def consume_fallback_pricing_request(
    metadata: Mapping[str, Any],
    model_plan: ResolvedModelExecutionPlan,
    *,
    primary_snapshot_id: UUID,
) -> tuple[dict[str, Any], tuple[UUID, ...]]:
    """Remove the client request and return fallback snapshot ids in chain order.

    The returned metadata is safe to extend with the service-generated projection.
    Callers must never persist the request key itself.
    """

    normalized = dict(metadata)
    if FROZEN_PRICING_CHAIN_KEY in normalized:
        raise PricingChainError("A client may not supply a frozen pricing chain.")
    requested = normalized.pop(FALLBACK_PRICING_REQUEST_KEY, None)
    fallback_count = len(model_plan.fallbacks)
    if fallback_count == 0:
        if requested not in (None, []):
            raise PricingChainError("Pricing snapshots were supplied for a primary-only model.")
        return normalized, ()
    if requested is None:
        raise PricingChainError(
            "A fallback model chain requires a pricing snapshot for each model."
        )
    if not isinstance(requested, Sequence) or isinstance(requested, (str, bytes)):
        raise PricingChainError("Fallback pricing snapshot ids must be a list.")

    ids: list[UUID] = []
    for raw in requested:
        try:
            ids.append(UUID(str(raw)))
        except (TypeError, ValueError):
            raise PricingChainError("A fallback pricing snapshot id is invalid.") from None
    if len(ids) != fallback_count:
        raise PricingChainError(
            "The fallback pricing chain must contain exactly one snapshot per fallback model."
        )
    if len(set(ids)) != len(ids) or primary_snapshot_id in ids:
        raise PricingChainError("Pricing snapshots must identify each model exactly once.")
    return normalized, tuple(ids)


def build_frozen_pricing_chain(
    metadata: Mapping[str, Any],
    model_plan: ResolvedModelExecutionPlan,
    snapshots: Sequence[PricingSnapshot],
) -> dict[str, Any]:
    """Validate a complete snapshot chain and return canonical variant metadata."""

    normalized = dict(metadata)
    normalized.pop(FALLBACK_PRICING_REQUEST_KEY, None)
    if not model_plan.fallbacks:
        if FROZEN_PRICING_CHAIN_KEY in normalized:
            raise PricingChainError("A primary-only model must not carry a frozen pricing chain.")
        if len(snapshots) != 1:
            raise PricingChainError("A primary-only model requires exactly one pricing snapshot.")
        snapshot = snapshots[0]
        if (
            snapshot.workspace_id != model_plan.primary.workspace_id
            or snapshot.provider != model_plan.primary.provider
            or snapshot.model != model_plan.primary.model
        ):
            raise PricingChainError("The primary pricing snapshot does not match the model.")
        _snapshot_hash(snapshot)
        return normalized

    projection = _build_projection(model_plan, snapshots)
    normalized[FROZEN_PRICING_CHAIN_KEY] = projection
    return normalized


def validate_frozen_pricing_chain(
    metadata: Mapping[str, Any],
    model_plan: ResolvedModelExecutionPlan,
    snapshots: Sequence[PricingSnapshot],
    *,
    primary_snapshot_id: UUID,
    primary_snapshot_hash: str,
) -> None:
    """Verify a persisted chain still matches its frozen profile/snapshot order."""

    if FALLBACK_PRICING_REQUEST_KEY in metadata:
        raise PricingChainError("A persisted variant still contains a pricing request.")
    if not model_plan.fallbacks:
        if FROZEN_PRICING_CHAIN_KEY in metadata:
            raise PricingChainError("A primary-only model carries an unexpected pricing chain.")
        if len(snapshots) != 1:
            raise PricingChainError("A primary-only model requires exactly one pricing snapshot.")
        snapshot = snapshots[0]
        if (
            snapshot.id != primary_snapshot_id
            or _snapshot_hash(snapshot) != primary_snapshot_hash
            or snapshot.provider != model_plan.primary.provider
            or snapshot.model != model_plan.primary.model
        ):
            raise PricingChainError("The primary pricing snapshot no longer matches the model.")
        return

    raw = metadata.get(FROZEN_PRICING_CHAIN_KEY)
    if raw is None:
        raise PricingChainError("The fallback model chain has no frozen pricing chain.")
    entries = _parse_projection(raw)
    frozen = _build_projection(model_plan, snapshots)
    if entries != frozen["models"]:
        raise PricingChainError("The frozen pricing chain changed or is out of chain order.")
    if (
        snapshots[0].id != primary_snapshot_id
        or _snapshot_hash(snapshots[0]) != primary_snapshot_hash
    ):
        raise PricingChainError("The primary pricing binding does not match the chain.")


def pricing_snapshot_ids_from_metadata(
    metadata: Mapping[str, Any],
    *,
    model_count: int,
    primary_snapshot_id: UUID,
) -> tuple[UUID, ...]:
    """Read the persisted snapshot ids without treating metadata prices as trusted."""

    if FALLBACK_PRICING_REQUEST_KEY in metadata:
        raise PricingChainError("A persisted variant still contains a pricing request.")
    raw = metadata.get(FROZEN_PRICING_CHAIN_KEY)
    if model_count == 1:
        if raw is not None:
            raise PricingChainError("A primary-only model carries an unexpected pricing chain.")
        return (primary_snapshot_id,)
    if raw is None:
        raise PricingChainError("The fallback model chain has no frozen pricing chain.")
    entries = _parse_projection(raw)
    if len(entries) != model_count:
        raise PricingChainError("The frozen pricing chain has the wrong model count.")
    ids = tuple(UUID(str(entry["pricing_snapshot_id"])) for entry in entries)
    if ids[0] != primary_snapshot_id or len(set(ids)) != len(ids):
        raise PricingChainError("Frozen pricing snapshots are duplicated or misordered.")
    return ids


async def load_pricing_snapshots(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    snapshot_ids: Sequence[UUID],
) -> tuple[PricingSnapshot, ...]:
    rows = list(
        await session.scalars(
            select(PricingSnapshot).where(
                PricingSnapshot.workspace_id == workspace_id,
                PricingSnapshot.id.in_(tuple(snapshot_ids)),
            )
        )
    )
    by_id = {row.id: row for row in rows}
    if len(by_id) != len(set(snapshot_ids)) or any(
        snapshot_id not in by_id for snapshot_id in snapshot_ids
    ):
        raise PricingChainError("A frozen pricing snapshot is missing or belongs elsewhere.")
    return tuple(by_id[snapshot_id] for snapshot_id in snapshot_ids)


async def frozen_budget_currency(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    variants: Sequence[Any],
    manifest: Mapping[str, Any],
    requested: str | None,
) -> str:
    """Bind an amount ceiling only if every frozen price is comparable."""
    refs: list[tuple[UUID, str]] = []
    try:
        for variant in variants:
            refs.append((variant.pricing_snapshot_id, variant.pricing_snapshot_hash))
            chain = variant.variant_metadata.get(FROZEN_PRICING_CHAIN_KEY)
            if chain is not None:
                for model in _parse_projection(chain):
                    refs.append(
                        (UUID(model["pricing_snapshot_id"]), model["pricing_snapshot_hash"])
                    )
        auxiliary = list(manifest.get("judge_pricing", ()))
        for name in ("interactive_layer2", "interactive_simulator"):
            if name in manifest:
                auxiliary.append(manifest[name])
        for ref in auxiliary:
            refs.append((UUID(ref["pricing_id"]), ref["pricing_hash"]))
        snapshots = await load_pricing_snapshots(
            session, workspace_id=workspace_id, snapshot_ids=[key for key, _ in refs]
        )
        codes = set()
        for snapshot, (_, expected) in zip(snapshots, refs, strict=True):
            if _snapshot_hash(snapshot) != expected:
                raise PricingChainError("Frozen budget price changed.")
            codes.add(_currency(snapshot.currency))
        if len(codes) == 1 and (requested is None or _currency(requested) in codes):
            return next(iter(codes))
    except (KeyError, AttributeError, TypeError, ValueError, DecimalException) as exc:
        raise PricingChainError("Cannot verify the frozen budget prices.") from exc
    raise PricingChainError("A cost ceiling requires one matching frozen currency.")


def _usage_amount(
    snapshot: PricingSnapshot, inputs: int, outputs: int, cached: int | None
) -> Decimal | None:
    regular = Decimal(str(snapshot.input_price_per_1m))
    output = Decimal(str(snapshot.output_price_per_1m))
    cache = (
        regular
        if snapshot.cached_input_price_per_1m is None
        else Decimal(str(snapshot.cached_input_price_per_1m))
    )
    if any(not price.is_finite() or price < 0 for price in (regular, output, cache)):
        raise ValueError("Invalid frozen rate.")
    # A missing cache count is immaterial only when the entire input is flat-rated.
    if cached is None and cache != regular:
        return None
    with localcontext() as ctx:
        ctx.prec = 60
        amount = regular * inputs + output * outputs
        if cached is not None:
            amount += (cache - regular) * cached
        return amount / 1_000_000


def _rounded_total(amounts: Sequence[Decimal]) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 60
        return sum(amounts, Decimal(0)).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_EVEN)


def price_aggregate_usage(
    snapshot: PricingSnapshot,
    *,
    input_tokens: int | None,
    output_tokens: int | None,
    cached_tokens: int | None,
) -> PricingComputation:
    """Price a legacy primary-only aggregate without changing its precision."""

    if input_tokens is None or output_tokens is None:
        return PricingComputation(None, None, "AGGREGATE_USAGE_UNKNOWN")
    try:
        inputs = _token_count(input_tokens)
        outputs = _token_count(output_tokens)
        cached = _token_count(cached_tokens) if cached_tokens is not None else None
        if cached is not None and cached > inputs:
            return PricingComputation(None, None, "CACHED_USAGE_INVALID")
        amount = _usage_amount(snapshot, inputs, outputs, cached)
        if amount is None:
            return PricingComputation(None, None, "AGGREGATE_USAGE_UNKNOWN")
        return PricingComputation(_rounded_total([amount]), _currency(snapshot.currency))
    except (DecimalException, TypeError, ValueError):
        return PricingComputation(None, None, "PRICING_SNAPSHOT_INVALID")


def price_model_attempts(
    attempts: Sequence[ModelCallAttempt],
    model_plan: ResolvedModelExecutionPlan,
    snapshots: Sequence[PricingSnapshot],
    *,
    collection_complete: bool,
) -> PricingComputation:
    """Sum every dispatched model attempt at the frozen rate for its actual model."""

    if not collection_complete:
        return PricingComputation(None, None, "ATTEMPT_COLLECTION_INCOMPLETE")
    if not attempts:
        return PricingComputation(None, None, "MODEL_ATTEMPTS_MISSING")
    if len(snapshots) != len(model_plan.chain):
        return PricingComputation(None, None, "PRICING_CHAIN_INCOMPLETE")

    identities = [(profile.provider, profile.model) for profile in model_plan.chain]
    if len(set(identities)) != len(identities):
        return PricingComputation(None, None, "PRICING_CHAIN_AMBIGUOUS")
    by_identity = {
        (profile.provider, profile.model): snapshot
        for profile, snapshot in zip(model_plan.chain, snapshots, strict=True)
    }
    amounts: dict[str, list[Decimal]] = {}
    for attempt in attempts:
        if attempt.source != "generation":
            return PricingComputation(None, None, "AUXILIARY_MODEL_UNPRICED")
        if attempt.attempt_status != "SUCCEEDED":
            return PricingComputation(None, None, "MODEL_ATTEMPT_FAILED")
        if not attempt.provider or not attempt.model:
            return PricingComputation(None, None, "MODEL_IDENTITY_UNKNOWN")
        snapshot = by_identity.get((attempt.provider, attempt.model))
        if snapshot is None:
            return PricingComputation(None, None, "MODEL_PRICE_UNMATCHED")

        try:
            inputs = _token_count(attempt.input_tokens)
            outputs = _token_count(attempt.output_tokens)
            cached = (
                _token_count(attempt.cached_tokens) if attempt.cached_tokens is not None else None
            )
            if cached is not None and cached > inputs:
                raise ValueError
            if (
                attempt.total_tokens is not None
                and _token_count(attempt.total_tokens) != inputs + outputs
            ):
                raise ValueError
        except (TypeError, ValueError):
            return PricingComputation(None, None, "ATTEMPT_USAGE_UNKNOWN")
        try:
            amount = _usage_amount(snapshot, inputs, outputs, cached)
            if amount is None:
                return PricingComputation(None, None, "ATTEMPT_USAGE_UNKNOWN")
            amounts.setdefault(_currency(snapshot.currency), []).append(amount)
        except (DecimalException, TypeError, ValueError):
            return PricingComputation(None, None, "PRICING_SNAPSHOT_INVALID")
    try:
        if len(amounts) != 1:
            subtotals = tuple(
                (code, _rounded_total(items)) for code, items in sorted(amounts.items())
            )
            return PricingComputation(None, None, "MIXED_CURRENCIES", subtotals)
        currency, values = next(iter(amounts.items()))
        return PricingComputation(_rounded_total(values), currency)
    except DecimalException:
        return PricingComputation(None, None, "PRICING_SNAPSHOT_INVALID")


def _build_projection(
    model_plan: ResolvedModelExecutionPlan,
    snapshots: Sequence[PricingSnapshot],
) -> dict[str, Any]:
    chain = model_plan.chain
    if len(snapshots) != len(chain):
        raise PricingChainError("The pricing chain must cover every primary and fallback model.")
    profile_ids = [profile.id for profile in chain]
    identities = [(profile.provider, profile.model) for profile in chain]
    if len(set(profile_ids)) != len(profile_ids) or len(set(identities)) != len(identities):
        raise PricingChainError("Model profile ids and provider/model identities must be unique.")

    models: list[dict[str, str]] = []
    for profile, snapshot in zip(chain, snapshots, strict=True):
        snapshot_hash = _snapshot_hash(snapshot)
        if (
            snapshot.workspace_id != profile.workspace_id
            or snapshot.provider != profile.provider
            or snapshot.model != profile.model
        ):
            raise PricingChainError("A pricing snapshot does not match its frozen model profile.")
        models.append(
            {
                "profile_id": str(profile.id),
                "provider": profile.provider,
                "model": profile.model,
                "pricing_snapshot_id": str(snapshot.id),
                "pricing_snapshot_hash": snapshot_hash,
            }
        )
    return {"schema_version": PRICING_CHAIN_SCHEMA_VERSION, "models": models}


def _parse_projection(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, Mapping) or set(raw) != {"schema_version", "models"}:
        raise PricingChainError("The frozen pricing chain shape is invalid.")
    if raw.get("schema_version") != PRICING_CHAIN_SCHEMA_VERSION:
        raise PricingChainError("The frozen pricing chain version is unsupported.")
    models = raw.get("models")
    if not isinstance(models, list) or not models:
        raise PricingChainError("The frozen pricing chain has no models.")
    required = {
        "profile_id",
        "provider",
        "model",
        "pricing_snapshot_id",
        "pricing_snapshot_hash",
    }
    normalized: list[dict[str, str]] = []
    for entry in models:
        if not isinstance(entry, Mapping) or set(entry) != required:
            raise PricingChainError("A frozen pricing-chain entry is malformed.")
        if any(not isinstance(entry[key], str) or not entry[key] for key in required):
            raise PricingChainError("A frozen pricing-chain entry has empty identity fields.")
        try:
            UUID(entry["profile_id"])
            UUID(entry["pricing_snapshot_id"])
        except (TypeError, ValueError):
            raise PricingChainError("A frozen pricing-chain id is invalid.") from None
        normalized.append({key: str(entry[key]) for key in required})
    if len({entry["profile_id"] for entry in normalized}) != len(normalized):
        raise PricingChainError("The frozen pricing chain repeats a model profile.")
    identities = {(entry["provider"], entry["model"]) for entry in normalized}
    snapshot_ids = {entry["pricing_snapshot_id"] for entry in normalized}
    if len(identities) != len(normalized) or len(snapshot_ids) != len(normalized):
        raise PricingChainError("The frozen pricing chain contains a duplicate model or price.")
    return normalized


def _snapshot_hash(snapshot: PricingSnapshot) -> str:
    actual = reproducibility_module.pricing_snapshot_content_hash(snapshot)
    if not isinstance(snapshot.content_hash, str) or actual != snapshot.content_hash:
        raise PricingChainError("A frozen pricing snapshot content hash is invalid.")
    return actual


def _token_count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError
    return value


def _currency(value: Any) -> str:
    if not isinstance(value, str) or len(value) != 3 or not value.isascii() or not value.isalpha():
        raise ValueError
    return value.upper()


__all__ = [
    "FALLBACK_PRICING_REQUEST_KEY",
    "FROZEN_PRICING_CHAIN_KEY",
    "ModelCallAttempt",
    "PRICING_CHAIN_SCHEMA_VERSION",
    "PricingChainError",
    "PricingComputation",
    "build_frozen_pricing_chain",
    "consume_fallback_pricing_request",
    "frozen_budget_currency",
    "load_pricing_snapshots",
    "price_aggregate_usage",
    "price_model_attempts",
    "pricing_snapshot_ids_from_metadata",
    "resolve_case_pricing",
    "validate_frozen_pricing_chain",
]
