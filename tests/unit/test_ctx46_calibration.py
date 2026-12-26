"""Check semantic sufficiency independently of generator metadata and the two prompts."""

import json
import re
from copy import deepcopy
from itertools import combinations, product

from scripts.ctx43_budget import estimate
from scripts.ctx43_score import score
from scripts.ctx43_trial import current, render, selection_window
from scripts.ctx46_calibration import probes


def _read(row, events):
    """None means no certificate, including when a required slot was masked."""
    day, scope, field = re.fullmatch(
        r"本月(\d+)日，(对应地点|该处本身)的(.+)是什么？只给码值。", row["question"]
    ).groups()
    place = row["object"]
    if scope == "对应地点":
        links = [
            m[1]
            for e in events
            if (m := re.fullmatch(place + r"本月唯一对应地点为(.+)。", e["text"]))
        ]
        if len(links) != 1:
            return None
        place = links[0]
    matches = [
        m
        for e in events
        if (
            m := re.fullmatch(
                place + "本月" + field + r"仅在(\d+)日至(\d+)日有效（含首尾），码值为(.+)。",
                e["text"],
            )
        )
    ]
    if len(matches) != 1:
        return None
    lo, hi, code = matches[0].groups()
    return ("answer", code) if int(lo) <= int(day) <= int(hi) else ("unknown", "")


def test_factorial_and_wire():
    rows = probes()
    families = {r["family"] for r in rows}
    conditions = ("short", "long-front", "long-middle", "long-back", "topic", "version")
    assert len(families) == 2 and len(rows) == 48
    sizes = {}
    for r in rows:
        assert set(r) == {
            "family",
            "sufficient",
            "joined",
            "condition",
            "events",
            "object",
            "question",
            "gold",
        }
        assert type(r["joined"]) is type(r["sufficient"]) is bool
        events = r["events"]
        assert len(events) == len({e["id"] for e in events}) == 6
        assert all(
            set(e) == {"id", "kind", "text"}
            and e["kind"] == "source"
            and re.fullmatch("e[1-9][0-9]*", e["id"])
            for e in events
        )
        size = estimate(render(events, current(r)))
        assert size <= selection_window(1536) - 160 - 60
        sizes[r["family"], r["sufficient"], r["joined"], r["condition"]] = size
    for f, s, j in product(families, (True, False), (True, False)):
        short, *long = [sizes[f, s, j, c] for c in conditions]
        assert short < min(long) and len(set(long)) == 1
    rows[0]["events"].clear()
    assert len(probes()[0]["events"]) == 6


def test_unique_proof_and_scoring():
    for row in probes():
        events, gold = row["events"], row["gold"]
        visible = [e["id"] for e in events]
        action, value = expected = _read(row, events)
        assert (action == "answer") == row["sufficient"]
        assert gold["values"] == ([value] if value else [])
        (refs,) = gold["groups"]
        assert len(refs) == 1 + row["joined"]
        assert set(gold["forbidden"]) == set(visible) - set(refs)
        for n in range(len(events) + 1):
            for subset in combinations(events, n):
                ids = [e["id"] for e in subset]
                proven = set(refs) <= set(ids)
                assert _read(row, subset) == (expected if proven else None)
                reply = json.dumps(dict(action=action, value=value, refs=ids))
                assert score(gold, reply, visible)["passed"] == (set(refs) == set(ids))
        for ref in refs:
            reply = json.dumps(dict(action=action, value=value, refs=refs))
            assert not score(gold, reply, [i for i in visible if i != ref])["passed"]


def test_interventions_and_reversal():
    rows = {(r["family"], r["sufficient"], r["joined"], r["condition"]): r for r in probes()}
    for (family, sufficient, joined, condition), row in rows.items():
        base = rows[family, sufficient, joined, "long-middle"]
        events = row["events"]
        assert row["gold"] == base["gold"] and current(row) == current(base)
        by_id = {e["id"]: e["text"] for e in events}
        other = rows[family, not sufficient, joined, condition]["events"]
        assert sum(by_id[e["id"]] != e["text"] for e in other) == 1
        assert events == rows[family, sufficient, not joined, condition]["events"]
        core = base["events"][1:-1]
        start = {"long-front": 0, "long-back": 2}.get(condition, 1)
        assert events[start : start + len(core)] == core
        if condition.startswith("long"):
            assert all(by_id[e["id"]] == e["text"] for e in base["events"])
        else:
            assert all(by_id[e["id"]] != e["text"] for e in base["events"][::5])
        changed = deepcopy(events)
        (link,) = [e for e in changed if "唯一对应地点" in e["text"]]
        old = rows[family, sufficient, False, condition]["object"]
        alternatives = [
            e["text"].split("本月")[0]
            for e in changed
            if "码值为" in e["text"] and not e["text"].startswith(old)
        ]
        outcomes = set()
        for place in alternatives:
            link["text"] = by_id[link["id"]].replace(old, place)
            outcome = _read(row, changed)
            assert outcome is not None
            outcomes.add(outcome)
        if joined:
            assert {a for a, _ in outcomes} == {"answer", "unknown"}
            if sufficient:
                assert _read(row, events) not in outcomes
        else:
            assert outcomes == {_read(row, events)}
