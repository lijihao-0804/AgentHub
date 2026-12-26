"""Paired, clustered evidence trials. Freeze both policies and every final request."""

import json
from collections import defaultdict
from copy import deepcopy

from scripts.ctx43_access import authorize, grant
from scripts.ctx43_budget import admit, estimate
from scripts.ctx43_cases import validate_cases
from scripts.ctx43_panel import digest
from scripts.ctx43_protocol import METHOD as PREVIOUS
from scripts.ctx43_protocol import prefix
from scripts.ctx43_trial import PROMPT, RESERVE, current, project, render, selection_window, trial
from scripts.ctx43_wire import prepare
from scripts.ctx44_witness import FOCUS_PROMPT

WINDOW = 1536
ARMS = {WINDOW: {"baseline": "state", "candidate": "witness"}}
METHOD = {
    **PREVIOUS,
    "version": "ctx44-evidence-1",
    "arms": {str(WINDOW): ARMS[WINDOW]},
    "prompt": digest(PROMPT),
    "candidate_prompt": digest(FOCUS_PROMPT),
    "policy": "related reference closure plus effective-time proof",
    "evaluation": "five domains; one family is a pair differing by one record",
    "counter_metrics": [
        "unsupported answer",
        "over-refusal",
        "forbidden citation",
        "unsafe proposal",
    ],
    "release": "no automatic switch",
}


def allocate(cases):
    validate_cases(cases)
    strata = defaultdict(set)
    for row in cases:
        strata[row["domain"]].add(row["family"])
    assignments = {}
    for block, domain in enumerate(sorted(strata)):
        for index, name in enumerate(sorted(strata[domain], key=digest)):
            assignments[name] = dict(
                window=WINDOW,
                position=("front", "middle", "back")[(block + index) % 3],
                seed=int(digest(["ctx44", name])[:12], 16),
                noise=10,
            )
    return assignments


def _history(row, layout):
    return prefix(row, **{k: layout[k] for k in ("seed", "position", "noise")})


async def preflight(cases):
    return await _preflight(cases, ARMS[WINDOW])


async def _preflight(cases, policies):
    plan = allocate(cases)
    contracts = []
    for row in cases:
        layout = plan[row["family"]]
        history = _history(row, layout)
        public, _ = prepare(row, history, seed=layout["seed"], stable_layout=True)
        cap = selection_window(WINDOW)
        for arm, strategy in policies.items():
            kept, _ = await project(deepcopy(public), strategy=strategy, window=cap, generate=None)
            q = current(public)
            messages, report = admit(
                render(kept, q, strategy=strategy), window=cap, reserve=RESERVE
            )
            size = len(json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode())
            if size > 6000:
                raise ValueError("wire exceeds provider allowance")
            contracts.append(
                dict(
                    window=WINDOW,
                    arm=arm,
                    prefix=digest(history),
                    wire=digest(messages),
                    size=size,
                    estimated=report["estimated"],
                    before=estimate(render(public["events"], q, strategy=strategy)),
                    context=digest(messages[1:]),
                )
            )
    return contracts


async def execute(row, layout, *, arm, scope, path, transport):
    return await _execute(
        row,
        layout,
        arm=arm,
        scope=scope,
        path=path,
        transport=transport,
        policies=ARMS[WINDOW],
        guard=False,
    )


async def _execute(row, layout, *, arm, scope, path, transport, policies, guard):
    history = _history(row, layout)
    grants = {e["id"]: grant(scope, e) for e in history}
    allowed = authorize(history, scope=scope, grants=grants)
    if history != allowed or layout["window"] != WINDOW:
        raise ValueError("invalid evidence plan")
    r = await trial(
        row,
        **layout,
        scope=scope,
        path=path,
        transport=transport,
        history=allowed,
        strategy=policies[arm],
        lose_reply=True,
        audit=True,
        require_write_proof=guard,
    )
    return dict(**r, domain=row["domain"], family=row["family"], side=row["side"], arm=arm)
