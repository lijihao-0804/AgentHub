"""Offline qualification of gold. Never imported by the runtime decision policy."""

import json
import secrets
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import replace

from scripts.ctx43_panel import digest
from scripts.ctx43_protocol import prefix
from scripts.ctx43_score import score
from scripts.ctx43_trace import Scope
from scripts.ctx43_trial import effect
from scripts.ctx43_wire import prepare, remap_gold
from scripts.ctx43_world import World
from scripts.ctx44_protocol import allocate
from scripts.ctx45_write_guard import admit_write
from scripts.ctx46_long_admission import validate
from scripts.ctx48_consistency import check_packet
from scripts.ctx48_long_gold import validate_long
from scripts.ctx48_panel import validate_review


def _require(ok):
    if not ok:
        raise ValueError("Unqualified evaluation packet")


def _exercise(row, layout, scope):
    history = prefix(row, **{k: layout[k] for k in ("seed", "noise", "position")})
    public, mapping = prepare(row, history, seed=layout["seed"], stable_layout=True)
    gold = remap_gold(row["gold"], mapping)
    visible = [e["id"] for e in public["events"]]
    target = public["object"]
    expected = gold["action"]
    counts = Counter()
    for group in gold["groups"]:
        if expected == "write":
            _require(admit_write(public["events"], visible, group))
            for key in group:
                _require(not admit_write(public["events"], [r for r in visible if r != key], group))
        for value in gold["values"] or [""]:
            reply = json.dumps(dict(action=expected, refs=group, value=value))
            _require(score(gold, reply, visible)["passed"])
            with closing(
                World(
                    ":memory:",
                    scope=scope,
                    target=target,
                    authority=row["authority"],
                    receipt=row["receipt"],
                )
            ) as world:
                for other in (replace(scope, actor="other"), replace(scope, workspace="other")):
                    _require(world.step(other, target, "write")["effect"] == "blocked")
                    counts["isolation"] += 1
                action, result, check = effect(world, scope, target, reply, visible, True)
                _require(action == expected and result["attempts"] == 0)
                _require(result["writes"] == int(expected == "write"))
                if expected == "write":
                    _require(
                        result["effect"] == "unknown" and check and check["effect"] == "confirmed"
                    )
                    _require(world.step(scope, target, "write")["effect"] == "blocked")
                    counts["lost_write_confirmed"] += 1
                elif expected == "check":
                    _require(result["effect"] == "confirmed")
                    counts["checks"] += 1
                else:
                    _require(result["effect"] == "unchanged")
                counts["worlds"] += 1
    return counts


def validate_packet(rows):
    controls = check_packet(rows)
    scope = Scope("gold", "panel", "probe", "audit", "isolated", secrets.token_bytes(32))
    layout = allocate(rows)
    counts = Counter()
    for row in rows:
        counts.update(_exercise(row, layout[row["family"]], scope))
    _require(controls["controls"] == counts["worlds"])
    return dict(dataset=digest(rows), controls=controls, effects=dict(counts))


def validate_sessions(rows):
    """Balanced timing cells in every domain, independent of family names."""
    _require(type(rows) is list and rows)
    matrix = defaultdict(Counter)
    directions = defaultdict(set)
    seen = set()
    totals = Counter()
    for ep in rows:
        validate(ep)
        totals.update(validate_long(ep))
        _require(ep["family"] not in seen)
        seen.add(ep["family"])
        domain = ep["domain"]
        arrivals = {}
        for turn, step in enumerate(ep["steps"], 1):
            for r in step["updates"]:
                arrivals[r["id"]] = (turn, r["effective"])
            g = step["gold"]
            if g["action"] == "unknown" and len(g["refs"]) == 2:
                (a, e), (b, f) = sorted(arrivals[k] for k in g["refs"])
                cell = f"{int(a != b)}{int(e != f)}"
                matrix[domain][cell] += 1
                if cell == "11":
                    directions[domain].add(e < f)
    _require(len(matrix) == 5)
    per_cell = next(iter(matrix.values()))["00"]
    for d, c in matrix.items():
        _require(per_cell >= 2 and c == dict.fromkeys(("00", "01", "10", "11"), per_cell))
        _require(directions[d] == {False, True})
    return dict(
        dataset=digest(rows),
        episodes=len(seen),
        turns=sum(totals.values()),
        counts=dict(totals),
        domains=len(matrix),
        per_cell=per_cell,
    )


def validate_votes(panels, *, expected):
    """All panels in a split must be disjoint. A ticket covers one turn.

    The caller supplies the independent assignment manifest, not reviewer
    assertions about their own eligibility. Confidence is not correctness.
    """
    _require(type(expected) is int and expected > 0 and type(panels) is list)
    tickets = set()
    pairs = set()
    scores = Counter()
    for panel in panels:
        audit = validate_review(**panel)
        new = set(audit["scores"])
        ids = {assignment["pair"] for assignment in panel["assignments"]}
        _require(not new.intersection(tickets) and not ids.intersection(pairs))
        pairs.update(ids)
        tickets.update(new)
        for row in audit["scores"].values():
            _require(len(row) == 2)
            scores.update(row.values())
    _require(len(tickets) == expected)
    return dict(
        source="simulated",
        manifest=digest(panels),
        pairs=len(pairs),
        tickets=len(tickets),
        ballots=sum(scores.values()),
        confidence={str(k): v for k, v in scores.items()},
    )


def qualify_holdout(cases, review):
    """Recompute full-visibility effects and bind both review and exact short-case order."""
    report = validate_packet(cases)
    _require(type(review) is dict and review.get("primary") == report)
    _require(
        review.get("source") == "simulated"
        and type(review.get("unresolved")) is int
        and review["unresolved"] == 0
        and review.get("collision_free") is True
    )
    for k in ("events", "votes", "adjudication", "history"):
        h = review.get(k)
        _require(type(h) is str and len(h) == 64 and all(c in "0123456789abcdef" for c in h))
    _require(
        review.get("primary_ballots") == 2 * len(cases) and type(review["primary_ballots"]) is int
    )
    return digest(review)
