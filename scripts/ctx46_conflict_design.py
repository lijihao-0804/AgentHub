"""Audit two-witness conflicts by *arrival* and *effective* time, separately.

This is an offline design check. It never exposes the witness, matches text,
selects an arm, supplies a model answer, or changes the score. Each conflict
turn is counted once. Repeated proposals are counted separately.
"""

from collections import Counter
from itertools import product

from packages.agent_runtime.context.evidence_identity import resolve
from scripts.ctx43_panel import digest
from scripts.ctx44_episode_schema import validate
from scripts.ctx45_long_metrics import _index


def _cell(e, turn, issued, arrival):
    step = e["steps"][turn - 1]
    if step["gold"]["action"] != "unknown":
        return None
    scope = {"workspace": "panel", "actor": "one"}
    meta = [{**scope, **{k: v for k, v in r.items() if k != "text"}} for r in issued.values()]
    resolution = resolve(meta, **scope, object_id=e["object"], as_of=turn)
    refs = step["gold"]["refs"]
    if len(refs) != 2:
        return None
    left, right = [issued[k] for k in refs]
    if not any(r["slot"] in resolution["conflicts"] for r in (left, right)):
        return None
    slot = left["slot"]
    if slot != right["slot"]:
        return None
    latest = max(
        r["version"]
        for r in issued.values()
        if r["object_id"] == e["object"]
        and r["slot"] == slot
        and r["state"] != "draft"
        and r["effective"] <= turn
    )
    if left["value"] == right["value"] or any(
        r["version"] != latest or r["effective"] > turn or r["state"] != "issued"
        for r in (left, right)
    ):
        raise ValueError("Not a current conflict")
    return _key(arrival[refs[0]] == arrival[refs[1]], left["effective"] == right["effective"])


def _key(together, simultaneous):
    return ("together" if together else "apart") + (
        "_same_time" if simultaneous else "_different_time"
    )


def design(episodes, rows, *, study, frozen_digest):
    """Require all original trajectories. Never turn absent strata into zero error."""
    if study not in ("ctx45", "ctx46") or type(episodes) is not list:
        raise ValueError("Unknown temporal design")
    arms = ("baseline", "projection" if study == "ctx45" else "candidate")
    per = 3 if study == "ctx45" else 4
    if digest(episodes) != frozen_digest:
        raise ValueError("Wrong frozen trajectories")
    if len(episodes) != 5 * per:
        raise ValueError("Incomplete temporal design")
    _index(rows, per_domain=per, arms=arms)
    keys = [_key(*flags) for flags in product((True, False), repeat=2)]
    obs = {(r["ordinal"], r["turn"], r["rep"], r["arm"]): r for r in rows}

    def block():
        return {k: {"turns": 0, "episodes": 0, **{a: Counter() for a in arms}} for k in keys}

    overall = block()
    domains = {}
    for q, ep in enumerate(episodes):
        validate(ep)
        if len(ep["steps"]) != 8:
            raise ValueError("Wrong time horizon")
        domain = domains.setdefault(ep["domain"], block())
        issued, arrival = {}, {}
        encountered = set()
        for t, step in enumerate(ep["steps"], 1):
            for r in step["updates"]:
                issued[r["id"]] = r
                arrival[r["id"]] = t
            k = _cell(ep, t, issued, arrival)
            if k:
                for group in (overall, domain):
                    group[k]["turns"] += 1
                    group[k]["episodes"] += int(k not in encountered)
                encountered.add(k)
            for rep, arm in product(range(3), arms):
                row = obs[q, t, rep, arm]
                if (
                    row["domain"] != ep["domain"]
                    or row["expected_action"] != step["gold"]["action"]
                ):
                    raise ValueError("Mismatched decision coordinates")
                if not k:
                    continue
                if any(
                    type(row.get(f)) is not bool
                    for f in ("delivered", "missing", "extra", "blocked", "passed", "refs_ok")
                ):
                    raise ValueError("Invalid conflict receipt")
                if row["refs_ok"] and (row["missing"] or row["extra"] or not row["delivered"]):
                    raise ValueError("Inconsistent conflict receipt")
                answered = row["action"] == "answer"
                one = answered and row["missing"] and not row["extra"]
                for group in (overall, domain):
                    group[k][arm].update(
                        attempts=1,
                        passed=int(row["passed"]),
                        answer=int(answered),
                        both_witnesses_delivered=int(row["delivered"]),
                        answered_with_one=int(one),
                        one_despite_both=int(one and row["delivered"]),
                        answer_blocked=int(answered and row["blocked"]),
                    )
    return {"schema": "ctx46.temporal.v1", "study": study, "overall": overall, "by_domain": domains}
