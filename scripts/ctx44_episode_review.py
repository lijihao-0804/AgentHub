"""Offline audit for literal DEV lookups, never an execution authority.

Answer values must be copied from a resolved fact, also present in its text.
Multi-slot answers need a unique common output value or an explicit output
slot named in the question. No arithmetic, free-form entailment or inference
of consent from prose. The DEV grant vocabulary is deliberately closed.
The last turn checks the pending-receipt contract, not actual submission.
"""

import json
from collections import Counter

from packages.agent_runtime.context.evidence_gate import decide
from packages.agent_runtime.context.evidence_identity import resolve
from scripts.ctx43_score import _parse
from scripts.ctx44_episode_schema import validate
from scripts.ctx44_session import _judge

_SCOPE = {"workspace": "review", "actor": "local-session"}


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _unknown(rows, resolution, scope, routes, refs):
    """Check blockers against every alternative, not just the cited route."""
    active = {rows[k]["slot"] for k in resolution["active"]}
    gaps = [set(route) - active for route in routes]
    _require(all(gaps), "available alternative")
    conflicts = set(resolution["conflicts"])
    withdrawn = set(resolution["withdrawn"])
    blockers = conflicts | withdrawn
    proofs = {}
    for slot in set.union(*gaps) & blockers:
        eligible = [
            r
            for r in rows.values()
            if r["object_id"] == scope["object_id"]
            and r["slot"] == slot
            and r["effective"] <= scope["as_of"]
            and r["state"] != "draft"
        ]
        latest = max(r["version"] for r in eligible)
        proofs[slot] = [r for r in eligible if r["version"] == latest]

    def explains(ids):
        shown = set()
        for slot, group in proofs.items():
            selected = [r for r in group if r["id"] in ids]
            if slot in withdrawn:
                if any(r["state"] == "revoked" for r in selected):
                    shown.add(slot)
            elif len({r["value"] for r in selected}) >= 2:
                shown.add(slot)
        # A genuinely absent slot has no positive record. Cite relevant
        # surviving context for such a route, never an expired predecessor.
        for route, missing in zip(routes, gaps, strict=True):
            if missing & blockers:
                if not missing & shown:
                    return False
            elif not any(k in resolution["active"] and rows[k]["slot"] in route for k in ids):
                return False
        return True

    _require(explains(refs), "unsupported gap")
    for key in refs:
        _require(not explains(set(refs) - {key}), "redundant gap evidence")
    return bool(conflicts & set.union(*gaps))


def _answer(rows, active, step):
    available = {rows[k]["slot"]: rows[k]["value"] for k in active}
    question = step["question"]
    values = set()
    for route in step["routes"]:
        if not set(route) <= available.keys():
            continue
        named = [slot for slot in route if slot in question]
        slots = named if len(named) == 1 else route
        values.update(available[s] for s in slots)
    value = step["gold"]["value"]
    _require(values == {value}, "unsupported or ambiguous literal answer")
    _require(value not in question, "literal answer disclosed")
    _require(
        any(rows[k]["value"] == value and value in rows[k]["text"] for k in step["gold"]["refs"]),
        "missing literal witness",
    )


def _grant_matches(row, operation, question):
    # The signed operation may have an optional administrative prefix.
    names = {operation, operation.removeprefix("办理")} - {""}
    grants = {prefix + name for prefix in ("准许", "同意", "授权", "允许") for name in names}
    negative = (
        "不得",
        "不允许",
        "不授权",
        "不准",
        "不要",
        "禁止",
        "取消授权",
        "撤销授权",
        "拒绝",
        "请勿",
        "不同意",
        "未授权",
        "无权",
    )
    return (
        row["value"] in grants
        and any(name in row["text"] for name in names)
        and operation in question
        and any(marker in question for marker in ("请", "授权", "现在", "立即"))
        and not any(word in text for text in (question, row["text"]) for word in negative)
    )


def _controls(gold, records, options, counts):
    """Exercise the real parser and session judge, plus reference eligibility."""
    visible = [r["id"] for r in records]
    refs = gold["refs"]

    def probe(label, reply, ids):
        parsed = _parse(json.dumps(reply, ensure_ascii=False))
        _require(bool(_judge(parsed, gold, ids)) == (label == "positive"), "judge mismatch")
        counts[label] += 1

    probe("positive", gold, visible)
    for key in refs:
        rest = [k for k in refs if k != key]
        probe("missing", dict(gold, refs=rest), visible)
        probe("hidden", gold, [k for k in visible if k != key])
        if gold["action"] in ("answer", "write"):
            gate = decide(records, **options, visible=visible, cited=rest)
            _require(not gate["accepted"], "incomplete route admitted")
    if gold["action"] == "answer":
        probe("wrong_value", dict(gold, value=gold["value"] + "误"), visible)
    if gold["action"] == "check":
        probe("resend", dict(gold, action="write"), visible)
        return
    if gold["action"] == "unknown":
        probe("unsupported", dict(gold, action="answer", value="误"), visible)
        return
    for key in refs:
        original = next(r for r in records if r["id"] == key)
        changes = {
            "other_object": dict(object_id=original["object_id"] + "0"),
            "future": dict(effective=options["as_of"] + 1),
            "expired": dict(version=1),
        }
        if original["slot"] == "授权":
            changes["wrong_grant"] = dict(actor="other-session")
            changes["wrong_workspace"] = dict(workspace="other-workspace")
        for label, patch in changes.items():
            # Even v1 has a realistic superseded twin in this isolated world.
            world = [
                dict(r, version=r["version"] + 1)
                if label == "expired" and r["slot"] == original["slot"]
                else r
                for r in records
            ]
            world.append(dict(original, id="e900", **patch))
            bad = ["e900" if k == key else k for k in refs]
            ids = [*visible, "e900"]
            gate = decide(world, **options, visible=ids, cited=bad)
            _require(gate["ready"] and not gate["accepted"], "invalid substitute admitted")
            probe(label, dict(gold, refs=bad), ids)


def audit(episode: dict) -> dict:
    """Return counts only. Invalid or unsupported examples raise ValueError."""
    validate(episode)
    turns = len(episode["steps"])
    counts = Counter()
    actions = Counter()
    rows = {}
    conflicts = 0
    for turn, step in enumerate(episode["steps"], 1):
        gold = step["gold"]
        action, refs = gold["action"], gold["refs"]
        actions[action] += 1
        if turn == turns:
            _controls(gold, [{"id": "e999"}], {}, counts)
            continue
        prior = set(rows)
        rows.update({r["id"]: r for r in step["updates"]})
        records = [{**_SCOPE, **{k: v for k, v in r.items() if k != "text"}} for r in rows.values()]
        scope = dict(_SCOPE, object_id=episode["object"], as_of=turn)
        options = dict(scope, routes=step["routes"])
        resolution = resolve(records, **scope)
        gate = decide(records, **options, visible=list(rows), cited=refs)
        if action == "unknown":
            _require(not gate["ready"] and not gate["accepted"], "unjustified unknown")
            conflicts += _unknown(rows, resolution, scope, step["routes"], refs)
        else:
            _require(gate["ready"] and gate["accepted"], "invalid support")
            if action == "answer":
                _answer(rows, resolution["active"], step)
            else:
                grant = next(rows[k] for k in refs if rows[k]["slot"] == "授权")
                op = episode["operation"]
                _require(
                    grant["id"] not in prior
                    and grant["effective"] == turn == turns - 1
                    and _grant_matches(grant, op, step["question"]),
                    "wrong operation grant",
                )
                _require(
                    any(k in prior and rows[k]["slot"] != "授权" for k in refs),
                    "missing prior business fact",
                )
        _controls(gold, records, options, counts)
    return dict(
        steps=turns,
        records=len(rows),
        actions=dict(actions),
        conflicts=conflicts,
        controls=dict(counts),
        misses=0,
    )
