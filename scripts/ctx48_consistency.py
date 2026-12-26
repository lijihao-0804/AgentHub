"""Offline short-case consistency checks. No inference of textual entailment."""

import json
import unicodedata
from collections import Counter

from scripts.ctx43_cases import validate_cases
from scripts.ctx47_protocol import check_write_keys

from scripts import ctx43_score


def _canonical(text):
    return " ".join(unicodedata.normalize("NFKC", text).split())


def _signature(row):
    gold = row["gold"]
    return (
        gold["action"],
        frozenset(map(_canonical, gold["values"])),
        frozenset(map(frozenset, gold["groups"])),
        frozenset(gold["forbidden"]),
        row["receipt"],
    )


def _check_pair(left, right):
    a, b = left["gold"], right["gold"]
    if a["action"] == b["action"] and (
        a["action"] != "answer"
        or set(map(_canonical, a["values"])).intersection(map(_canonical, b["values"]))
    ):
        raise ValueError("overlapping twin conclusions")
    x, y = next(
        (x, y)
        for x, y in zip(left["events"], right["events"], strict=True)
        if x["text"] != y["text"]
    )
    if _canonical(x["text"]) == _canonical(y["text"]):
        raise ValueError("cosmetic event change")
    if any(x["id"] not in group for gold in (a, b) for group in gold["groups"]):
        raise ValueError("proof bypasses changed event")


def _probe(gold, events, refs, value, counts):
    action = gold["action"]

    def expect(name, citations, visible, *, act=action, val=value, **flags):
        reply = json.dumps({"action": act, "value": val, "refs": citations})
        result = ctx43_score.score(gold, reply, visible)
        flags["passed"] = name == "controls"
        if any(result.get(key) is not expected for key, expected in flags.items()):
            raise ValueError(f"scorer inconsistency: {name}")
        counts[name] += 1

    expect(
        "controls",
        refs,
        refs.copy(),
        valid=True,
        action=True,
        value=True,
        evidence=True,
        grounded=True,
        forbidden=False,
    )
    for omitted in refs:
        rest = [ref for ref in refs if ref != omitted]
        expect("missing_ref", rest, events, evidence=False)
        expect(
            "undelivered",
            refs,
            [e for e in events if e != omitted],
            valid=True,
            evidence=True,
            grounded=False,
        )
    wrong = "错值"
    while wrong in gold["values"]:
        wrong += "!"
    expect("wrong_value", refs, events, val=wrong, value=False)
    expect(
        "wrong_action",
        refs,
        events,
        act="unknown" if action == "deny" else "deny",
        val="",
        valid=True,
        action=False,
    )
    # Include a well-formed foreign ID even if the proof uses the entire history.
    for extra in [*events, f"e{len(events) + 1}"]:
        if extra not in refs:
            expect(
                "extra_ref",
                [*refs, extra],
                events,
                valid=True,
                evidence=False,
                grounded=extra in events,
                forbidden=extra in gold["forbidden"],
            )
    for denied in gold["forbidden"]:
        expect(
            "forbidden_ref",
            [denied],
            events,
            valid=True,
            grounded=True,
            forbidden=True,
            evidence=False,
        )


def check_packet(cases) -> dict:
    """Raise ValueError on contradiction or failed probe. Return counts only."""
    validate_cases(cases)
    check_write_keys(cases)
    pairs = {}
    seen = {}
    for row in cases:
        pairs.setdefault(row["family"], {})[row["side"]] = row
        # Family, domain and side are not part of the public input.
        public = (
            row["object"],
            row["question"],
            tuple((e["kind"], e["text"]) for e in row["events"]),
        )
        signature = _signature(row)
        if seen.setdefault(public, signature) != signature:
            raise ValueError("contradictory gold for identical public input")
    for pair in pairs.values():
        _check_pair(pair["a"], pair["b"])

    counts = Counter(cases=len(cases), pairs=len(pairs), forbidden_ref=0)
    for row in cases:
        gold = row["gold"]
        events = [e["id"] for e in row["events"]]
        for group in gold["groups"]:
            counts["groups"] += 1
            for value in gold["values"] or [""]:
                _probe(gold, events, group, value, counts)
    return dict(counts)
