"""Opt-in pruning for verified read propositions. No language or gold parser.

The host, never the model, authenticates an exact object, conclusion and set
of currently applicable facts. It can certify an empty support set for an
irrelevant but visible source. A missing mapping does not mean irrelevant.
This check cannot establish semantic truth. No premise can be synthesized.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from itertools import combinations

from packages.agent_runtime.context.evidence_requirements import assess
from scripts.ctx43_trace import Scope


@dataclass(frozen=True)
class Supports:
    binding: str
    routes: tuple[tuple[str, ...], ...]
    facts: tuple[tuple[str, tuple[str, ...]], ...]


def _binding(scope, target, action, conclusion, routes, facts):
    if not isinstance(scope, Scope) or any(
        type(s) is not str or not s.strip() for s in (target, action, conclusion)
    ):
        raise ValueError("Invalid claim")
    return scope.ref(
        "proof:"
        + json.dumps(
            [target, action, conclusion, routes, facts], ensure_ascii=False, separators=(",", ":")
        )
    )


def bind(
    *,
    scope: Scope,
    target: str,
    action: str,
    conclusion: str,
    routes: list[list[str]],
    proofs: dict[str, list[str]],
) -> Supports:
    """Bind only verified premises from this exact post-budget delivery."""
    if action not in ("answer", "check"):
        raise ValueError("Expected read proposition")
    assess(routes, {})
    if type(proofs) is not dict or len(proofs) > 128 or len(routes) > 32:
        raise ValueError("Proof budget exceeded")
    for key, slots in proofs.items():
        if type(key) is not str or not re.fullmatch(r"e[1-9][0-9]{0,7}", key):
            raise ValueError("Invalid source")
        if type(slots) is not list or len(slots) > 64:
            raise ValueError("Expected bounded premise list")
    assess(routes, {k: v for k, v in proofs.items() if v})
    paths = tuple(tuple(row) for row in routes)
    facts = tuple((k, tuple(v)) for k, v in proofs.items())
    return Supports(_binding(scope, target, action, conclusion, paths, facts), paths, facts)


def prune(
    support: Supports,
    *,
    scope: Scope,
    target: str,
    action: str,
    conclusion: str,
    cited: list[str],
    still_authorized: Callable[[], bool],
) -> list[str] | None:
    """Return a shortest verified subset, or defer. Never change a decision.

    Empty or unbound citations are never repaired. Ties follow input order.
    Authorization covers the current session, object and evidence revision.
    """
    if still_authorized() is not True or support.binding != _binding(
        scope, target, action, conclusion, support.routes, support.facts
    ):
        raise PermissionError("Invalid evidence scope")
    facts = dict(support.facts)
    if (
        type(cited) is not list
        or not 1 <= len(cited) <= 12
        or any(type(k) is not str or k not in facts for k in cited)
        or len(cited) != len(set(cited))
    ):
        return None
    slots = {s for p in support.routes for s in p}
    if len(slots) > 128:
        return None
    bits = {s: 1 << i for i, s in enumerate(sorted(slots))}
    need = [sum(bits[s] for s in route) for route in support.routes]
    contribution = {k: sum(bits.get(s, 0) for s in facts[k]) for k in cited}
    for size in range(1, len(cited) + 1):
        for subset in combinations(cited, size):
            covered = 0
            for k in subset:
                covered |= contribution[k]
            if any(covered & required == required for required in need):
                # Independently verify sufficiency and deletion-minimality.
                result = assess(
                    [list(p) for p in support.routes],
                    {k: list(facts[k]) for k in subset},
                    list(subset),
                )
                if not result["minimal"] or still_authorized() is not True:
                    raise PermissionError("Inactive evidence scope")
                return list(subset)
    return None
