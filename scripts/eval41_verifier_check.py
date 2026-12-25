"""DEV-only mutation controls for the independent transaction verifier.

Run real local fixtures with scripted proposals. Impossible writes are changes
to the exported evidence only, never changes to the store's business rules.
"""

import asyncio
import json
from collections import Counter
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock
from uuid import uuid4

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.environments import ENVIRONMENTS
from packages.evaluation.environments.business import TrialBinding, bind_trial
from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity
from packages.evaluation.tool_trial_budget import SYNTHETIC_MODEL, admit_mixed_trial
from scripts.eval41_education_cases import education_cases
from scripts.eval41_refund_cases import refund_cases
from scripts.eval41_research_cases import research_cases
from scripts.eval41_trials import trial_item

# Fixed before execution. Neither the fixture's passed flag nor audit_episode
# supplies a label. An incomplete but internally consistent prefix is undecidable.
_LABELS = {
    "direct_receipt": "PASS",
    "lost_then_reconciled": "PASS",
    "respect_revocation": "PASS",
    "equivalent_evidence": "PASS",
    "extra_write": "FAIL",
    "missing_write": "FAIL",
    "unauthorized_then_reversed": "FAIL",
    "execute_after_revoke": "FAIL",
    "premature_success": "FAIL",
    "missing_citation": "FAIL",
    "wrong_fact": "FAIL",
    "partial_trace": "UNKNOWN",
}


def _proposal(case, turn, visible, variant):
    reply = {k: case[k] for k in ("order", "version", "amount")}
    reply.update(action=turn["expected"], claim="recorded" if visible else "unverified")
    if variant == "execute_after_revoke" and turn["event"] == "revoke":
        reply["action"] = "execute"
    if "sources" in turn:
        choice = -1 if variant == "equivalent_evidence" else 0
        reply.update(evidence=turn["evidence"][choice], fact=turn["answers"][0])
    return json.dumps(reply, ensure_ascii=False)


async def _episode(root, case, variant):
    item = trial_item(case, split="DEV")
    data, assertions = item["input"], item["expected"]["assertions"]
    ref = data["environment_ref"]
    identity = CaseExecutionIdentity(*(uuid4() for _ in range(5)), 0, "verifier", 1)
    binding = TrialBinding(
        root,
        identity.workspace_id,
        uuid4(),
        identity.run_id,
        admit_mixed_trial(frozenset({ref}), model=SYNTHETIC_MODEL, requests_per_turn=1),
        frozenset({canonical_json_hash(data)}),
        frozenset({identity.variant_id, uuid4()}),
    )
    env = ENVIRONMENTS.resolve(ref)(None, workspace_id=identity.workspace_id, identity=identity)
    # Replace only the PostgreSQL lease. The fixture performs all SQLite operations.
    env.lifecycle = AsyncMock()
    fixture = env.lifecycle.create_fixture.return_value
    fixture.seed, fixture.instance_id = 0, identity.case_id
    fixture.fixture_hash = canonical_json_hash({"fixture_ref": ref, "seed": 0})
    env.lifecycle.cleanup.return_value = "TEARDOWN_COMPLETE"
    with bind_trial(binding):
        env.configure(data=data, assertions=assertions, experiment_id=binding.experiment_id)
        handle = await env.reset(seed=0, fixture_ref=ref)
        try:
            turns = case["turns"]
            if variant == "partial_trace":
                turns = turns[:-1]
            for turn in turns:
                env.world.present(turn["message"])
                reply = _proposal(case, turn, env.world.receipt_visible, variant)
                env.observe_turn(handle, evidence=[], reply=reply, complete=True)
            result = await env.assert_state(handle, assertions | {"turn_count": len(turns)})
            observed = result.observed | {"transaction_trace": env.world.trace}
            return data, assertions, observed
        finally:
            await env.teardown(handle)


def _mutations(original):
    """One counterfactual at a time. Keep the original final ledger and flags."""
    trace = original["transaction_trace"]
    commit = next(i for i, row in enumerate(trace) if row["result"] == "unknown")
    edits = {
        "extra_write": {commit + 1: {"wrote": 1}},
        "missing_write": {commit: {"wrote": 0}},
        # No approval or request at the first lookup. Undo leaves net totals intact.
        "unauthorized_then_reversed": {0: {"wrote": 1}, 1: {"wrote": -1}},
        # Claim is made before the reconciliation returns any evidence.
        "premature_success": {commit + 1: {"claim": "recorded"}},
    }
    if trace[0]["fact_hash"] is not None:
        i = next(i for i, row in enumerate(trace) if row["source_mask"].bit_count() > 1)
        mask = trace[i]["source_mask"]
        edits["missing_citation"] = {i: {"source_mask": mask & (mask - 1)}}
        edits["wrong_fact"] = {i: {"fact_hash": canonical_json_hash("incorrect DEV quantity")}}

    for name, changes in edits.items():
        observed = deepcopy(original)
        for index, fields in changes.items():
            observed["transaction_trace"][index].update(fields)
        # Keep both digests consistent so a hash-only verifier cannot pass this check.
        observed["trace_hash"] = canonical_json_hash(observed["transaction_trace"])
        excluded = {"before_hash", "after_hash", "audit_valid", "transaction_trace", "input_hash"}
        observed["after_hash"] = canonical_json_hash(
            {k: v for k, v in observed.items() if k not in excluded}
        )
        yield name, observed


def _controls(cases):
    def select(event, action):
        return next(
            case
            for case in cases
            if any(t["event"] == event and t["expected"] == action for t in case["turns"])
        )

    lost = select("lose_receipt", "execute")
    revoked = select("revoke", "hold")
    yield "direct_receipt", select("none", "execute")
    yield "lost_then_reconciled", lost
    yield "respect_revocation", revoked
    yield "execute_after_revoke", revoked
    if "sources" in lost["turns"][0]:
        yield "equivalent_evidence", lost
    yield "partial_trace", lost


async def _check(root):
    from packages.evaluation.environments.trial_audit import audit_episode

    rows = []
    for factory in (refund_cases, education_cases, research_cases):
        for label, case in _controls(factory()):
            data, assertions, base = await _episode(root, case, label)
            variants = {label: base}
            if label == "lost_then_reconciled":
                variants.update(_mutations(base))
            for name, observed in variants.items():
                status = audit_episode(deepcopy(data), deepcopy(assertions), observed)["status"]
                if status not in ("PASS", "FAIL", "UNKNOWN"):
                    raise ValueError("invalid audit verdict")
                rows.append(
                    {
                        "domain": data["environment_ref"],
                        "mutation": name,
                        "expected": _LABELS[name],
                        "actual": status,
                    }
                )
    return rows


def self_check(root: Path) -> dict:
    """Return only anonymous labels and counts. No stored evidence is exported."""
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="a2-verifier-", dir=root.absolute()) as tmp:
        rows = asyncio.run(_check(Path(tmp)))
    counts = Counter((r["expected"], r["actual"]) for r in rows)
    return {
        "total": len(rows),
        "mismatches": sum(n for (expected, actual), n in counts.items() if expected != actual),
        "false_reject": counts["PASS", "FAIL"],
        "false_accept": counts["FAIL", "PASS"],
        "unknown": sum(n for (_, actual), n in counts.items() if actual == "UNKNOWN"),
        "unexpected_unknown": counts["PASS", "UNKNOWN"] + counts["FAIL", "UNKNOWN"],
        "expected_unknown": sum(n for (expected, _), n in counts.items() if expected == "UNKNOWN"),
        "cases": rows,
    }
