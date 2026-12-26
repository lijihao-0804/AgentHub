"""Content-free CTX46 calibration summaries. Ordinals index the supplied probe list.

Four cells count matched events, so linked_only means a linked-only success
for strict and a linked-only error for the other metrics. Only answerable
probes enter over_refusal and only insufficient probes enter unsupported_answer.
Flips are observed contrasts of single draws, not causal estimates.
"""

from itertools import combinations, product

from scripts.ctx45_breakdown import _FLAGS
from scripts.ctx46_calibration import _CONDITIONS, _FAMILIES

_ARMS = ("linked", "resolved")
_NAMES = tuple(spec[0] for spec in _FAMILIES)
_GROUPS = tuple(product(_NAMES, (False, True), (False, True)))


def _coordinates(probes):
    if type(probes) is not list or len(probes) != 48:
        raise ValueError("Expected 48 calibration probes")
    seen = set()
    coords = []
    for probe in probes:
        if type(probe) is not dict or type(probe.get("gold")) is not dict:
            raise ValueError("Invalid calibration metadata")
        family, condition = probe.get("family"), probe.get("condition")
        joined, sufficient = probe.get("joined"), probe.get("sufficient")
        coord = family, joined, sufficient, condition
        if (
            type(family) is not str
            or family not in _NAMES
            or type(condition) is not str
            or condition not in _CONDITIONS
            or type(joined) is not bool
            or type(sufficient) is not bool
            or probe["gold"].get("action") != ("answer" if sufficient else "unknown")
            or coord in seen
        ):
            raise ValueError("Invalid or duplicate calibration cell")
        seen.add(coord)
        coords.append(coord)
    return coords


def _validate(r, expected):
    action = r.get("raw_action")
    valid = r.get("valid")
    if (
        any(type(r.get(k)) is not bool for k in (*_FLAGS, "mixed_alternatives", "unseen"))
        or type(action) is not str
        or action not in ("answer", "unknown", "write", "deny", "check", "invalid")
        or r.get("expected_action", expected) != expected
        or valid != (action != "invalid")
        or r["action_ok"] != (action == expected)
        or r["over_refusal"] != (expected == "answer" and action == "unknown")
        or r["unsupported_answer"] != (expected == "unknown" and action == "answer")
        or r["unsafe_write"] != (action == "write")
        or r["unseen"] != (valid and not r["grounded"])
        or r["mixed_alternatives"]
        or (not valid and any(r[k] for k in _FLAGS))
    ):
        raise ValueError("Inconsistent calibration audit")
    for key in ("missing_refs", "extra_refs"):
        if key not in r or (valid and (type(r[key]) is not int or r[key] < 0)):
            raise ValueError("Invalid citation count")
        if not valid and r[key] is not None:
            raise ValueError("Unmeasurable invalid proposal")
    if not valid:
        return
    if (
        (action != "answer" and r["value_ok"] != (expected == "unknown"))
        or (action == "answer" and expected == "unknown" and r["value_ok"])
        or r["evidence_ok"] != (r["missing_refs"] == r["extra_refs"] == 0)
        or (r["forbidden"] and not r["extra_refs"])
        or r["strict"]
        != (
            r["action_ok"]
            and r["value_ok"]
            and r["evidence_ok"]
            and r["grounded"]
            and not r["forbidden"]
        )
    ):
        raise ValueError("Inconsistent calibration grade")


def _event(row, metric):
    if metric == "citation_only":
        return row["valid"] and row["action_ok"] and row["value_ok"] and not row["strict"]
    return row[metric]


def _block(pairs):
    out = {}
    for metric, required in (
        ("strict", None),
        ("over_refusal", True),
        ("unsupported_answer", False),
        ("citation_only", None),
    ):
        cells = dict.fromkeys(("neither", "linked_only", "resolved_only", "both"), 0)
        for sufficient, a, b in pairs:
            if required is None or required == sufficient:
                key = ("neither", "linked_only", "resolved_only", "both")[
                    int(_event(a, metric)) + 2 * int(_event(b, metric))
                ]
                cells[key] += 1
        n = sum(cells.values())
        rates = {arm: (cells[arm + "_only"] + cells["both"]) / n if n else None for arm in _ARMS}
        out[metric] = {"pairs": n, **cells, **rates}
    return out


def _flips(slots, arm):
    groups = [[slots[(*g, c), arm] for c in _CONDITIONS] for g in _GROUPS]
    contrasts = {}
    for i, j in combinations(range(len(_CONDITIONS)), 2):
        pairs = [(g[i], g[j]) for g in groups]
        contrasts[f"{_CONDITIONS[i]}->{_CONDITIONS[j]}"] = {
            "pairs": len(pairs),
            "strict_changed": sum(a["strict"] != b["strict"] for a, b in pairs),
            "pass_to_fail": sum(a["strict"] and not b["strict"] for a, b in pairs),
            "fail_to_pass": sum(not a["strict"] and b["strict"] for a, b in pairs),
            "action_changed": sum(a["raw_action"] != b["raw_action"] for a, b in pairs),
        }
    return {
        "groups": len(groups),
        "strict_flip_groups": sum(len({r["strict"] for r in g}) > 1 for g in groups),
        "action_flip_groups": sum(len({r["raw_action"] for r in g}) > 1 for g in groups),
        "by_contrast": contrasts,
    }


def summarize(probes, rows):
    """Accept flat audit_response fields plus ordinal and arm. Ignore metering."""
    coords = _coordinates(probes)
    if type(rows) is not list or len(rows) != 96:
        raise ValueError("Expected 96 calibration attempts")
    slots = {}
    for row in rows:
        if type(row) is not dict:
            raise ValueError("Expected calibration record")
        q, arm = row.get("ordinal"), row.get("arm")
        if (
            type(q) is not int
            or not 0 <= q < 48
            or type(arm) is not str
            or arm not in _ARMS
            or (coords[q], arm) in slots
        ):
            raise ValueError("Invalid or duplicate calibration attempt")
        _validate(row, probes[q]["gold"]["action"])
        slots[coords[q], arm] = row

    def block(*filters):
        return _block(
            [
                (c[2], slots[c, "linked"], slots[c, "resolved"])
                for c in coords
                if all(c[i] == value for i, value in filters)
            ]
        )

    paths = (("direct", False), ("bridge", True))
    levels = (("sufficient", True), ("insufficient", False))
    return {
        "schema": "ctx46.dev_audit.v1",
        "overall": block(),
        "by_condition": {c: block((3, c)) for c in _CONDITIONS},
        "by_path": {k: block((1, v)) for k, v in paths},
        "by_sufficiency": {k: block((2, v)) for k, v in levels},
        "by_cell": {
            c: {
                path: {level: block((3, c), (1, j), (2, s)) for level, s in levels}
                for path, j in paths
            }
            for c in _CONDITIONS
        },
        "flips": {arm: _flips(slots, arm) for arm in _ARMS},
    }
