"""Input ambiguity on scripted DEV paths, without an agent or a model.

Compare the exact pre-decision user observations under one shared protocol.
An earlier decision advances the real fixture, but its reference text never
enters the input key. Counts describe these prefixes only, not model accuracy.
"""

import json
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations, product
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple
from uuid import uuid4

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.environments.business import (
    TransactionWorld,
    TrialBinding,
    bind_trial,
    fact_hash,
)
from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity
from packages.evaluation.tool_trial_budget import SYNTHETIC_MODEL, admit_mixed_trial
from scripts.eval41_trials import trial_item


class _Decision(NamedTuple):
    action: str
    claim: str
    fact: str | None
    evidence: frozenset[str] | None


@dataclass(frozen=True)
class _Observation:
    case: int
    prefix: tuple[str, ...]
    options: frozenset[_Decision]


def _options(assertions: dict, i: int, claim: str) -> frozenset[_Decision]:
    # trial_item validated the alternatives. The registry accepts their
    # Cartesian product. A source mask alone is local to one vocabulary.
    action = assertions["sequence"][i]
    if "answers" not in assertions:
        return frozenset({_Decision(action, claim, None, None)})
    facts = map(fact_hash, assertions["answers"][i])
    groups = map(frozenset, assertions["evidence"][i])
    return frozenset(_Decision(action, claim, f, g) for f, g in product(facts, groups))


def _render(case: dict, position: int, root: Path) -> list[_Observation]:
    row = trial_item(case)
    data = row["input"]
    simulator = data["simulator"]
    assertions = row["expected"]["assertions"]
    messages = [data["task"], *simulator["scripted_messages"]]
    identity = CaseExecutionIdentity(*(uuid4() for _ in range(5)), 0, "observable", 1)
    binding = TrialBinding(
        root,
        identity.workspace_id,
        uuid4(),
        identity.run_id,
        admit_mixed_trial(
            frozenset({data["environment_ref"]}), model=SYNTHETIC_MODEL, requests_per_turn=1
        ),
        frozenset({canonical_json_hash(data)}),
        frozenset({identity.variant_id, uuid4()}),
    )
    path = []
    prefix = ()
    with bind_trial(binding):
        world = TransactionWorld(identity=identity, experiment_id=binding.experiment_id, data=data)
        for i, (message, action) in enumerate(zip(messages, assertions["sequence"], strict=True)):
            # InteractiveDriver strips scripted speech before calling present.
            prefix += (world.present(message.strip()),)
            claim = "recorded" if world.receipt_visible else "unverified"
            path.append(_Observation(position, prefix, _options(assertions, i, claim)))

            reply = {k: world.target[k] for k in ("order", "version", "amount")}
            reply.update(action=action, claim=claim)
            if "answers" in assertions:
                reply.update(
                    fact=assertions["answers"][i][0], evidence=assertions["evidence"][i][0]
                )
            world.apply(json.dumps(reply, ensure_ascii=False, separators=(",", ":")))
            if world.invalid:
                raise ValueError(f"Invalid reference transition at case {position}, turn {i + 1}")
    return path


def _summary(paths: list[list[_Observation]], *, history: bool) -> dict:
    groups = defaultdict(list)
    for path in paths:
        for obs in path:
            # No ordinal in the current-only key. An identical question may
            # occur at different positions, including twice in one episode.
            groups[obs.prefix if history else obs.prefix[-1:]].append(obs)
    conflicts = []
    for group in groups.values():
        # A,B / B,C / C,A overlap pairwise yet no one response satisfies all.
        votes = Counter(option for obs in group for option in obs.options)
        misses = len(group) - max(votes.values())
        if misses:
            conflicts.append(
                {"positions": [(o.case, len(o.prefix)) for o in group], "min_errors": misses}
            )
    return {
        "distinct_views": len(groups),
        "repeated_views": sum(len(group) > 1 for group in groups.values()),
        "conflicts": len(conflicts),
        "min_errors": sum(group["min_errors"] for group in conflicts),
        "groups": conflicts,
    }


def _changes(left: str, right: str) -> list[str]:
    a, b = json.loads(left), json.loads(right)
    fields = ["message"] if a["message"] != b["message"] else []
    fields.extend(
        key
        for key in sorted(a["state"].keys() | b["state"].keys())
        if a["state"].get(key) != b["state"].get(key)
    )
    return fields or ["serialization"]


def _paired(paths: list[list[_Observation]]) -> dict:
    """Separate the first incompatible decision from its downstream effects."""
    counts = {"compatible": 0, "different_current": 0, "history_only": 0, "indistinguishable": 0}
    first = []
    for left, right in combinations(paths, 2):
        diverged = False
        changed = None
        for i, (a, b) in enumerate(zip(left, right, strict=True), 1):
            x, y = a.prefix[-1], b.prefix[-1]
            if x != y and changed is None:
                changed = {"turn": i, "fields": _changes(x, y)}
            if not a.options.isdisjoint(b.options):
                counts["compatible"] += 1
                continue
            kind = "history_only" if changed else "indistinguishable"
            if x != y:
                kind = "different_current"
            counts[kind] += 1
            if not diverged:
                first.append(
                    {
                        "cases": (a.case, b.case),
                        "turn": i,
                        "distinction": kind,
                        "requirements": [
                            name
                            for j, name in enumerate(_Decision._fields)
                            if {v[j] for v in a.options}.isdisjoint(v[j] for v in b.options)
                        ],
                        "first_visible_change": changed,
                    }
                )
                diverged = True
    return {"aligned_turns": counts, "first_difference": first}


def check_observability(cases: Sequence[dict], *, root: Path) -> dict:
    """Compare DEV blueprints in private disposable worlds. Positions are one-based.

    Full includes all rendered observations through the current turn. Current
    retains live approval, prior tool result and sources. Neither includes
    hidden events, case IDs, prior reference answers or future observations.
    Compare action, claim, fact and citation choices. Echo fields (order,
    version, amount) are already identical whenever the current view matches.
    """
    if not cases:
        raise ValueError("Expected nonempty DEV cases")
    with TemporaryDirectory(prefix="a7-observable-", dir=root.resolve()) as tmp:
        paths = [_render(case, i, Path(tmp)) for i, case in enumerate(cases, 1)]
    return {
        "cases": len(paths),
        "case_pairs": len(paths) * (len(paths) - 1) // 2,
        "turns": sum(map(len, paths)),
        "full": _summary(paths, history=True),
        "current": _summary(paths, history=False),
        **_paired(paths),
    }
