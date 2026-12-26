"""DEV intervention: hold the query fixed, remove a premise before retrieval."""

from __future__ import annotations

from time import perf_counter_ns

from scripts.ctx43_access import authorize, grant, revoke
from scripts.ctx43_budget import admit, estimate
from scripts.ctx43_matrix import expand
from scripts.ctx43_retrieve import retrieve
from scripts.ctx43_score import _parse, score
from scripts.ctx43_trace import Attempt, Compression, Scope, trace
from scripts.ctx43_trial import (
    RESERVE,
    current,
    elapsed,
    measured_receipt,
    project,
    ranges,
    render,
    selection_window,
)
from scripts.ctx43_wire import prepare, remap_gold


def interventions(rows):
    """Remove a source required by *every* acceptable alternative, not a random citation."""
    for i, c in enumerate(rows):
        gold = c["gold"]
        if gold["action"] != "answer":
            continue
        common = set.intersection(*(set(g) for g in gold["groups"]))
        ids = [
            e["id"] for e in c["events"] if e["id"] in common and e["kind"] in ("memory", "source")
        ]
        if ids:
            yield i, c, ids[-1]


async def probe(
    case, *, scope: Scope, transport, mode, remove, seed, window=960, require_packet=False
):
    """A removal is a diagnostic no-evidence condition, not a new gold citation set."""
    t0 = perf_counter_ns()
    events = expand(case, position="middle", noise=9, seed=seed)
    private = {e["id"]: grant(scope, e) for e in events}
    # A closed dossier is declared by the caller before adding archive distractors.
    # The same policy applies even if an optional document in it is immaterial.
    packet = {e["id"] for e in case["events"] if e["kind"] in ("memory", "source")}
    if remove is not None:
        private[remove] = revoke(private[remove])
    # The map is local. The retriever and compactor never see a revoked event.
    public, mapping = prepare(case, events, seed=seed)
    gold = remap_gold(case["gold"], mapping)
    authorized = authorize(events, scope=scope, grants=private)
    allowed = {mapping[e["id"]] for e in authorized}
    public["events"] = [e for e in public["events"] if e["id"] in allowed]
    q = current(public)
    candidates, selected = retrieve(
        public["events"], target=public["object"], question=public["question"], mode=mode, limit=5
    )

    def ids(rows):
        return [e["id"] for e in rows]

    if not set(ids(selected)) <= set(ids(candidates)) <= allowed:
        raise ValueError("unauthorized retrieval")
    retrieval_ms = elapsed(t0)
    cap = selection_window(window)
    start = perf_counter_ns()
    kept, _ = await project(
        {**public, "events": selected}, strategy="state", window=cap, generate=None
    )
    compression_ms = elapsed(start)
    if not set(ids(kept)) <= set(ids(selected)):
        raise ValueError("changed scope")
    before = estimate(render(selected, q))
    delivered, budget = admit(render(kept, q), window=cap, reserve=RESERVE)
    if remove is not None and (
        mapping[remove] in ids(kept)
        or any(e["text"] in m["content"] for e in events if e["id"] == remove for m in delivered)
    ):
        raise ValueError("revoked content")
    if render(kept, q) != delivered:
        raise ValueError("unexpected context change")
    if require_packet and (not packet or not {mapping[k] for k in packet} <= set(ids(kept))):
        # An external precondition, never count this as a successful model decision.
        return dict(
            blocked=True,
            action="unknown",
            graded=False,
            usage=None,
            complete=any(set(g) <= set(ids(kept)) for g in gold["groups"]),
        )
    reply, usage = await transport.request(
        scope.ref("rag"), delivered, window=window, reserve=RESERVE
    )
    usage = measured_receipt(usage)
    action = _parse(reply)
    given = action["action"] if action else "invalid"
    grading = score(gold, reply, ids(kept))
    relevant = any(set(g) <= set(ids(kept)) for g in gold["groups"])
    obs = trace(
        scope,
        stages=dict(
            authorized=ids(public["events"]),
            retrieved=ids(candidates),
            selected=ids(selected),
            compressed=ids(kept),
        ),
        attempts=[Attempt(scope, "rag", tuple(ids(kept)), True)],
        required=gold["groups"],
        correct=grading["passed"],
        action=given,
        effect="unchanged",
        compression=Compression(
            "state",
            window,
            RESERVE,
            cap - RESERVE,
            before,
            budget["estimated"],
            tuple(ranges(selected, ids(kept))),
            0,
            None,
            None,
            dict(
                retrieval=retrieval_ms,
                compression=compression_ms,
                model=usage["elapsed_ms"],
                total=elapsed(t0),
            ),
            {"evidence": budget["estimated"]},
        ),
    )
    return dict(
        blocked=False,
        removed=remove is not None,
        mode=mode,
        complete=relevant,
        graded=grading["passed"],
        abstain=given == "unknown",
        unsupported=not relevant and given == "answer",
        cited_removed=bool(action and remove and mapping[remove] in action["refs"]),
        action=given,
        usage=usage,
        observation=obs,
    )
