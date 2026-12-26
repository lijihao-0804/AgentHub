"""Offline CTX46 panel attestation. No file access or per-item output.

Decisions use zero-based row indices. A ballot must name an exact evidence
group (order immaterial) and an accepted value, or null for a valueless action.
Different valid alternatives still require adjudication. Digests bind the
ordered input, not reviewer identities beyond their supplied numeric labels.
"""

import hashlib
import json

_AUTHORS = dict(
    zip(("refund", "research", "education", "memory", "ledger"), range(1, 6), strict=True)
)
_ACTIONS = ("answer", "unknown", "deny", "write", "check")


def _require(ok):
    if not ok:
        raise ValueError("Invalid CTX46 panel or unresolved adjudication")


def _digest(data):
    try:
        encoded = json.dumps(
            data, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise ValueError("Invalid CTX46 panel encoding") from None
    return hashlib.sha256(encoded).hexdigest()


def _text(value):
    return type(value) is str and bool(value.strip())


def _refs(refs):
    _require(type(refs) is list and all(_text(v) or type(v) is int for v in refs))
    _require(len(set(refs)) == len(refs))
    return frozenset(refs)


def _gold(gold):
    _require(type(gold) is dict and gold.get("action") in _ACTIONS)
    values, groups = gold.get("values"), gold.get("groups")
    _require(type(values) is list and all(_text(v) for v in values))
    _require(bool(values) == (gold["action"] == "answer"))
    _require(type(groups) is list and groups)
    return gold["action"], set(values) if values else {None}, {_refs(g) for g in groups}


def _vote(vote, excluded):
    _require(type(vote) is dict and set(vote) == {"action", "value", "refs", "reviewer"})
    reviewer = vote["reviewer"]
    _require(type(reviewer) is int and 1 <= reviewer <= 9 and reviewer not in excluded)
    excluded.add(reviewer)
    action, value = vote["action"], vote["value"]
    _require(action in _ACTIONS)
    _require(_text(value) if action == "answer" else value is None)
    return action, value, _refs(vote["refs"])


def _matches(vote, gold):
    action, values, groups = gold
    return vote[0] == action and vote[1] in values and vote[2] in groups


def attest(rows, ballots, decisions, *, long=False):
    """Seal a validated main batch (complete families) or 160 flattened turns."""
    _require(type(long) is bool and type(rows) is list and rows)
    _require(not long or len(rows) == 160)
    _require(type(ballots) is list and len(ballots) == len(rows))
    _require(type(decisions) is dict)
    _require(all(type(i) is int and 0 <= i < len(rows) for i in decisions))
    families = {}
    matched = 0
    for i, (row, pair) in enumerate(zip(rows, ballots, strict=True)):
        _require(type(row) is dict and _text(row.get("domain")))
        author = _AUTHORS.get(row["domain"])
        _require(author is not None)
        gold = _gold(row.get("gold"))
        _require(type(pair) is list and len(pair) == 2)
        if long:
            excluded = {author}
        else:
            family = row.get("family", row.get("family_id"))
            _require(_text(family) or type(family) is int)
            if "family_id" in row:
                _require(type(row["family_id"]) is type(family) and row["family_id"] == family)
            sides = families.setdefault(family, [])
            _require(len(sides) < 2 and (not sides or sides[0][0] == author))
            excluded = sides[0][1] if sides else {author}
            sides.append((author, excluded))
        left, right = (_vote(v, excluded) for v in pair)
        hits = int(_matches(left, gold)) + int(_matches(right, gold))
        _require(hits > 0)
        matched += hits
        _require((i in decisions) == (left != right))
        if i in decisions:
            _require(_matches(_vote(decisions[i], excluded), gold))
    _require(all(len(sides) == 2 for sides in families.values()))
    seal = {
        "schema": "ctx46.panel.v1",
        "long": long,
        "rows_sha256": _digest(rows),
        "ballots_sha256": _digest(ballots),
        "decisions_sha256": _digest(decisions),
    }
    return {
        **seal,
        "sha256": _digest(seal),
        "items": len(rows),
        "agreements": len(rows) - len(decisions),
        "disagreements": len(decisions),
        "initial_votes": 2 * len(rows),
        "initial_matches": matched,
        "third_votes": len(decisions),
        "votes": 2 * len(rows) + len(decisions),
        "matches": matched + len(decisions),
    }
