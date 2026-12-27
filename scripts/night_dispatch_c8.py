"""Experimental answer-only adapter. No default arm, transport or global registration."""

from packages.model_gateway.contracts import ResolvedModelExecutionPlan
from packages.model_gateway.effort import choose_effort
from packages.model_gateway.night_exact import select_profile
from packages.model_gateway.quantity_shape import shape_proof
from packages.model_gateway.short_quantity import short_proof
from scripts import night_dispatch as base
from scripts.night_dispatch_activation import prepare_answer

SUPPORTED_ARMS = ("C8",)


def _verified(current, text: str):
    """Two disjoint proofs: unit-free binary operations and counted stock.

    The first reuses the unchanged C7 parser. Its word-problem and unit
    branches cannot promote a request here. No answer enters a prompt.
    """
    direct = short_proof(current, bound_task=text)
    if direct and direct.calculation.source == "binary":
        return direct
    return shape_proof(current, bound_task=text)


def build_request(task: str, text: str, arm: str) -> dict:
    """Use the admitted B request unchanged. Only a verified low may become off."""
    if task != "answer" or arm != "C8" or type(text) is not str:
        raise ValueError("expected answer text and explicit C8")
    plan = ResolvedModelExecutionPlan(base.profile("answer"))
    _, request = prepare_answer(plan, text, "B")
    primary = plan.primary
    caps = primary.capabilities
    if (
        caps.streaming
        and {"off", "low", "high"}.issubset(caps.reasoning_modes)
        and choose_effort(request) == "low"
    ):
        primary = select_profile(
            primary,
            request,
            verify=lambda current: _verified(current, text),
            reduce_budget=False,
        )
    fixture = base.ProviderCredential(provider=primary.provider, base_url=base.BASE)
    return base.native(primary, fixture, request, stream=True)
