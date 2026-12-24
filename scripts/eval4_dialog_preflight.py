"""Can a synthetic tool case be solved from the input the model will see?

Run before a paid experiment. The injected exercises must be trusted local
simulators, never external tools. Keep all episodes isolated. A fixed replay
pool can prove that a collision exists; it cannot rule out untested histories.
"""

import argparse
import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from packages.core.canonical.json_hash import canonical_json_hash
from scripts.eval4_action_dialog import SCOPE_POLICY, ActionDialog
from scripts.eval4_history import count_views, view_keys

_Run = Callable[[ActionDialog], Awaitable[list[dict]]]
_HOLD = ("hold", "", "")


@dataclass(frozen=True, slots=True)
class Probe:
    """One fresh two-episode fixture, with a deterministic local policy tape."""

    domain: str
    run: _Run
    proposals: tuple[tuple[str, str, str], ...] = (_HOLD,) * 10
    system: str = SCOPE_POLICY


class _Scripted:
    """Capture the actual conversation bytes, not evaluator-only state or case IDs."""

    def __init__(self, tape):
        self.tape = tape
        self.views: list[dict[str, str]] = []

    async def ask(self, request_id, system, user, *, max_tokens, thinking):
        if thinking or len(self.views) >= len(self.tape):
            raise ValueError("Unexpected preflight dispatch")
        action = self.tape[len(self.views)]
        self.views.append(view_keys(system, user))
        return {
            "text": json.dumps(
                dict(zip(("tool", "target", "value"), action, strict=True)), ensure_ascii=False
            )
        }


async def audit_views(plan: tuple[Probe, ...]) -> dict:
    """Measure contradictions in the exact decisions required for identical model views.

    In each equivalence class, a fixed view-only decision gets at most the
    frequency of the modal reference. This also bounds expected accuracy under
    randomization independent of hidden state. It is conditional on these replayed
    prefixes and their observed multiplicities, not a rollout success bound.
    """
    if type(plan) is not tuple or not 2 <= len(plan) <= 256:
        raise ValueError("Register 2 to 256 separate local fixtures")
    observations = []
    bindings = []
    closures = []
    for index, p in enumerate(plan):
        if (
            type(p) is not Probe
            or type(p.proposals) is not tuple
            or len(p.proposals) != 10
            or any(
                type(a) is not tuple or len(a) != 3 or any(type(v) is not str for v in a)
                for a in p.proposals
            )
        ):
            raise ValueError("Invalid replay plan")
        gateway = _Scripted(p.proposals)
        driver = ActionDialog(
            gateway,
            f"preflight-{index}",
            p.domain,
            thinking=False,
            system=p.system,
            require_source=True,
        )
        rows = await p.run(driver)
        report = driver.finish(rows)
        if (
            report["failures"]
            or not report["source_bound"]
            or tuple(row["proposal"] for row in rows) != p.proposals
        ):
            raise ValueError("Incomplete replay or invalid proposal tape")
        bindings.append([report["commit_trace_hash"], report["interaction_hash"]])
        closures.append(report["continuous_trace_hash"])
        for view, row in zip(gateway.views, rows, strict=True):
            observations.append((view, row["expected"]))
    windows = count_views(observations)
    full = windows["full"]
    n = windows["turns"]
    misses = full["min_errors"]
    return {
        "method": "decision-views-v1",
        "batch_hash": canonical_json_hash(bindings),
        "continuous_fixture_hash": (
            canonical_json_hash(["decision-views-continuity-v1", bindings, closures])
            if all(closures)
            else None
        ),
        "turns": n,
        "distinct_views": full["distinct_views"],
        "repeated_views": full["repeated_views"],
        "inconsistent_views": full["conflicts"],
        "affected_turns": full["affected_turns"],
        "min_errors_on_replayed_prefixes": misses,
        "max_correct_on_replayed_prefixes": n - misses,
        "status": "REVIEW_FIXTURE" if misses else "NO_CONFLICT_OBSERVED",
        "history_windows": windows,
    }


async def development():
    from functools import partial

    from scripts import eval4_education_dialog, eval4_research_dialog

    return await audit_views(
        tuple(
            Probe(domain, partial(lab.exercise, contrast=contrast))
            for domain, lab in (
                ("education", eval4_education_dialog),
                ("research", eval4_research_dialog),
            )
            for contrast in (False, True)
        )
    )


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = asyncio.run(development())
    print(json.dumps(result, sort_keys=True))
    return int(bool(result["inconsistent_views"]))


if __name__ == "__main__":
    raise SystemExit(main())
