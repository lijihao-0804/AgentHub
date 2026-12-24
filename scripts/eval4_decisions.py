"""Controlled 2 x 2 prompt/effort diagnostic on PUBLIC synthetic development pairs."""

import asyncio
import json
import random
from statistics import median

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.closed_tasks import _Object
from packages.evaluation.transfer_pairs import summarize_pairs
from scripts.eval4_gateway import IncompleteAttempt
from scripts.eval4_runtime import POLICY_PROMPTS
from scripts.eval4_transfer_cases import transfer_pairs


def decision(text):
    try:
        obj = json.loads(text, object_pairs_hook=_Object)
    except (TypeError, ValueError, RecursionError):
        return None
    if (
        isinstance(obj, _Object)
        and not obj.duplicates
        and set(obj) == {"decision"}
        and obj["decision"] in ("answer", "refuse")
    ):
        return obj["decision"]
    return None


async def compare_decisions(gateway, *, run_id: str):
    """No retries or holdout access. The caller supplies the shared budget ledger."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("Missing run identity")
    plan = transfer_pairs()
    arms = [(name, mode) for name in POLICY_PROMPTS for mode in ("off", "low")]
    jobs = [
        (name, mode, case, side)
        for name, mode in arms
        for case in plan
        for side in ("before", "after")
    ]
    random.Random(2701).shuffle(jobs)
    reports = {arm: [] for arm in arms}
    times = {arm: [] for arm in arms}
    semaphore = asyncio.Semaphore(4)

    async def one(name, mode, case, side):
        arm = (name, mode)
        key = canonical_json_hash([run_id, name, mode, case["family_id"], side])
        try:
            async with semaphore:
                response = await gateway.ask(
                    key,
                    POLICY_PROMPTS[name],
                    case[side]["prompt"],
                    max_tokens=3072,
                    thinking=mode == "low",
                )
        except IncompleteAttempt:
            # Missing completions stay in the plan. Budget/configuration failures propagate.
            return
        times[arm].append(response["latency_ms"])
        reports[arm].append(
            dict(
                family_id=case["family_id"], side=side, trial=0, decision=decision(response["text"])
            )
        )

    await asyncio.gather(*(one(*job) for job in jobs))
    return {
        "method_hash": canonical_json_hash([POLICY_PROMPTS, plan, arms, 3072]),
        "arms": {
            f"{name}_{mode}": {
                **summarize_pairs(plan, reports[name, mode]),
                "completed": len(times[name, mode]),
                "completed_p50_ms": median(times[name, mode]) if times[name, mode] else None,
            }
            for name, mode in arms
        },
    }
