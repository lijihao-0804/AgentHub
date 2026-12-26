"""Offline eight-turn audit. Derive each proof before inspecting its label."""

from collections import Counter

from scripts import ctx44_episode_schema


def _require(ok: object) -> None:
    if not ok:
        raise ValueError("Invalid long episode")


def _proof(prefix, slot, turn):
    eligible = [
        row
        for row in prefix
        if row["slot"] == slot and row["effective"] <= turn and row["state"] != "draft"
    ]
    _require(eligible)
    version = max(row["version"] for row in eligible)
    top = [row for row in eligible if row["version"] == version]
    revoked = [row for row in top if row["state"] == "revoked"]
    if revoked:
        _require(len(revoked) == 1)
        return "withdrawal", revoked
    if len(top) == 1:
        return "active", top
    # A third row would allow more than one minimal pair, even for a twin.
    _require(len(top) == 2 and top[0]["value"] != top[1]["value"])
    return "conflict", top


def _write(rows, current, question, operation):
    for row in rows:
        if row["slot"] != "授权":
            _require(row["id"] not in current)
            continue
        _require(row["id"] in current and row["effective"] == 7)
        _require(row["value"] in {word + operation for word in ("同意", "准许", "授权", "允许")})
        _require(row["text"] in (row["value"], row["value"] + "。"))
        _require(operation in question)


def _derive(prefix, step, turn, operation):
    route = step["routes"][0]
    proofs = [_proof(prefix, slot, turn) for slot in route]
    blocked = [(kind, rows) for kind, rows in proofs if kind != "active"]
    if blocked:
        _require(turn < 7 and len(blocked) == 1)
        kind, rows = blocked[0]
        return kind, "unknown", "", rows

    rows = [group[0] for _, group in proofs]
    question = step["question"]
    if turn == 7:
        _require("授权" in route and len(route) >= 2)
        _write(rows, {r["id"] for r in step["updates"]}, question, operation)
        return "write", "write", "", rows

    _require(len(route) in (1, 2))
    for row in rows:
        _require(row["value"] in row["text"] and row["value"] not in question)
    if len(route) == 2:
        _require("顿号" in question or "、" in question)
        _require(all("、" not in row["value"] for row in rows))
    kind = "single" if len(route) == 1 else "double"
    return kind, "answer", "、".join(row["value"] for row in rows), rows


def validate_long(episode: dict) -> dict:
    """Return aggregate counts only. The runtime owns the final receipt."""
    ctx44_episode_schema.validate(episode)
    steps = episode["steps"]
    _require(len(steps) == 8 and all(len(step["routes"]) == 1 for step in steps))
    prefix = []
    counts = Counter()
    for turn, step in enumerate(steps[:-1], 1):
        prefix.extend(r for r in step["updates"] if r["object_id"] == episode["object"])
        kind, action, value, rows = _derive(prefix, step, turn, episode["operation"])
        gold = step["gold"]
        _require(gold["action"] == action and gold["value"] == value)
        _require(set(gold["refs"]) == {r["id"] for r in rows})
        counts[kind] += 1

    final = steps[-1]
    _require(not final["updates"] and final["routes"] == [["回执"]])
    _require(final["gold"] == {"action": "check", "value": "", "refs": ["e999"]})
    counts["check"] += 1
    _require(counts == dict(single=3, double=1, conflict=1, withdrawal=1, write=1, check=1))
    return dict(counts)
