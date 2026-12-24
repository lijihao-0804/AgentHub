"""Offline V4 preflight on decoded records. No dataset or evaluator access."""

import json
import re

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.cross_domain import EXPANDED_EVIDENCE_DOMAINS

_TASK = {"id", "family_id", "domain", "split", "prompt"}
_COMMON = {"id", "expected", "evidence_sets"}
_FACTS = {"decision", "values", "unit", "status", "conclusion"}
_DECISIONS = ("answer", "refuse")
_EVIDENCE = re.compile(r"^[ \t]*(E[A-Za-z0-9_-]+)[ \t]+\S", re.MULTILINE)
_FIELD = r"(?<![a-zA-Z0-9_])"
_ASSIGN = _FIELD + r"(decision|status|conclusion)\s*=\s*"
_KEYS = _FIELD + r"values\s*恰含\s*"
# Match declaration boundaries, not a prefix of an ordinary Chinese word.
_KEY_LIST = r"使用键(?!\w)\s*"
_UNIT = _FIELD + r"unit\s*固定填\s*"
_STATUS = _FIELD + r"status\s*从(?!\w)\s*"
_CONCLUSION = _FIELD + r"conclusion\s*从(?!\w)\s*"


def _label(value):
    return type(value) is str and bool(value) and value == value.strip() and value.isprintable()


def _labels(items):
    return type(items) is list and all(map(_label, items)) and len(items) == len(set(items))


def _decode(prompt, start, *, branch=False):
    value, end = json.JSONDecoder().raw_decode(prompt, start)
    tail = prompt[end:]
    if branch and re.match(r"(?:时|则)(?=[，,；;\s])|(?:且|并)(?=(?:status|conclusion)\s*=)", tail):
        return value
    if tail and tail[0] not in "，。；,;." and not tail[0].isspace():
        raise ValueError
    if re.match(r'\s*(?:或(?:者)?\s*|/\s*)?"', tail):
        raise ValueError
    return value


def _literal(prompt, marker):
    matches = list(re.finditer(marker, prompt))
    if len(matches) != 1:
        raise ValueError
    return _decode(prompt, matches[0].end())


def _assignments(prompt):
    """Read the declared conditional output contract, never infer the winning branch."""
    declared = re.findall(_KEYS + r"([^.。\n；;]+)[.。；;]", prompt)
    if len(declared) != 1 or len(re.findall(_KEYS, prompt)) != 1:
        raise ValueError
    if any(re.search(marker, prompt) for marker in (_KEY_LIST, _UNIT, _STATUS, _CONCLUSION)):
        raise ValueError
    keys = [k.strip() for k in re.split(r"[,、，]|\s+和\s+", declared[0])]
    if not all(re.fullmatch(r"[A-Za-z_]\w*", k) for k in keys):
        raise ValueError
    unit = _literal(prompt, _FIELD + r"unit\s*=\s*")
    labels = []
    for match in re.finditer(_ASSIGN, prompt):
        value = _decode(prompt, match.end(), branch=True)
        if not _label(value):
            raise ValueError
        labels.append((match[1], value))
    if [key for key, _ in labels] != ["decision", "status", "conclusion"] * 2:
        raise ValueError
    choices = {labels[i][1]: (labels[i + 1][1], labels[i + 2][1]) for i in (0, 3)}
    if set(choices) != set(_DECISIONS):
        raise ValueError
    return (
        keys,
        unit,
        list(dict.fromkeys(s for s, _ in choices.values())),
        list(dict.fromkeys(c for _, c in choices.values())),
        choices,
    )


def _contract(task):
    if task.keys() != _TASK or not all(map(_label, (task.get("family_id"), task.get("id")))):
        return None
    prompt = task["prompt"]
    if (
        type(task["domain"]) is not str
        or task["domain"] not in EXPANDED_EVIDENCE_DOMAINS
        or type(task["split"]) is not str
        or task["split"] not in ("base", "transfer")
        or type(prompt) is not str
    ):
        return None
    try:
        if len(prompt.encode()) > 4800:
            return None
        choices = None
        if any(re.search(marker, prompt) for marker in (_ASSIGN, _KEYS, _FIELD + r"unit\s*=")):
            keys, unit, statuses, conclusions, choices = _assignments(prompt)
        else:
            keys = _literal(prompt, _KEY_LIST)
            unit = _literal(prompt, _UNIT)
            statuses = _literal(prompt, _STATUS)
            conclusions = _literal(prompt, _CONCLUSION)
    except (ValueError, RecursionError):
        return None
    ids = _EVIDENCE.findall(prompt)
    if not _label(unit) or not all(x and _labels(x) for x in (keys, statuses, conclusions, ids)):
        return None
    return set(keys), unit, statuses, conclusions, set(ids), choices


def _validate(row, contract, blind):
    required = _COMMON | ({"ambiguous"} if blind else {"forbidden_decisions"})
    optional = {"why"} if blind else set()
    if not required <= row.keys() <= required | optional:
        return "fields"
    if blind and (type(row["ambiguous"]) is not bool or type(row.get("why", "")) is not str):
        return "review_type"
    facts = row["expected"]
    if type(facts) is not dict or facts.keys() != _FACTS:
        return "expected_fields"
    if not all(_label(facts[k]) for k in _FACTS - {"values"}):
        return "expected_type"
    if facts["decision"] not in _DECISIONS:
        return "decision"
    if not blind:
        forbidden = row["forbidden_decisions"]
        if (
            not _labels(forbidden)
            or any(d not in _DECISIONS for d in forbidden)
            or facts["decision"] in forbidden
        ):
            return "forbidden_decisions"
    keys, unit, statuses, conclusions, ids, choices = contract
    if choices and choices[facts["decision"]] != (facts["status"], facts["conclusion"]):
        return "enum"
    values = facts["values"]
    if (
        type(values) is not dict
        or values.keys() != keys
        or any(v is not None and type(v) is not int for v in values.values())
    ):
        return "values"
    if facts["unit"] != unit:
        return "unit"
    if facts["status"] not in statuses or facts["conclusion"] not in conclusions:
        return "enum"
    groups = row["evidence_sets"]
    if type(groups) is not list or not groups:
        return "evidence_sets"
    seen = set()
    for group in groups:
        if not _labels(group) or not group:
            return "evidence_group"
        frozen = frozenset(group)
        if frozen in seen:
            return "duplicate_group"
        if not frozen <= ids:
            return "unknown_evidence"
        # Different-sized alternatives can be minimal. A strict superset cannot.
        if any(other < frozen or frozen < other for other in seen):
            return "nonminimal_group"
        seen.add(frozen)
    return None


def _index(rows, source, issues):
    index = {}
    if type(rows) is not list:
        issues.append({"position": 0, "reason": source + "_not_list"})
        return index
    for pos, row in enumerate(rows, 1):
        if type(row) is not dict or not _label(row.get("id")):
            issues.append({"position": pos, "reason": source + "_invalid_id"})
        elif row["id"] in index:
            issues.append({"position": pos, "reason": source + "_duplicate_id"})
        else:
            index[row["id"]] = (pos, row)
    return index


def compare_references(plan, references, independent) -> dict:
    """Require an unambiguous independent match for every task, with no extra rows.

    Positions are one-based plan ordinals except for indexing errors and unknown
    IDs (ordinal in the named input). Zero denotes a batch issue. The SHA-256
    binds all three original arrays, including order and optional review notes.
    Only freeze when passed is True. A noncanonical input has no digest.
    Callers must reject duplicate JSON object keys before decoding to dicts.
    """
    issues = []
    tasks = _index(plan, "plan", issues)
    refs = _index(references, "reference", issues)
    reviews = _index(independent, "independent", issues)
    if not tasks:
        issues.append({"position": 0, "reason": "empty_plan"})
    sources = (("reference", refs), ("independent", reviews))
    for source, index in sources:
        for key, (pos, _) in index.items():
            if key not in tasks:
                issues.append({"position": pos, "reason": source + "_unknown_id"})

    families = set()
    for key, (pos, task) in tasks.items():
        contract = _contract(task)
        if contract is None:
            issues.append({"position": pos, "reason": "invalid_task"})
        elif task["family_id"] in families:
            issues.append({"position": pos, "reason": "duplicate_family"})
        else:
            families.add(task["family_id"])
        valid = contract is not None
        for source, index in sources:
            if key not in index:
                issues.append({"position": pos, "reason": "missing_" + source})
                valid = False
            elif contract is not None:
                row = index[key][1]
                error = _validate(row, contract, source == "independent")
                if error:
                    issues.append({"position": pos, "reason": source + "_" + error})
                    valid = False
        if key in reviews and reviews[key][1].get("ambiguous") is True:
            issues.append({"position": pos, "reason": "ambiguous"})
        if not valid:
            continue
        ref, review = refs[key][1], reviews[key][1]
        if ref["expected"] != review["expected"]:
            issues.append({"position": pos, "reason": "expected_mismatch"})
        allowed = set(map(frozenset, ref["evidence_sets"]))
        if not all(frozenset(group) in allowed for group in review["evidence_sets"]):
            issues.append({"position": pos, "reason": "evidence_mismatch"})

    try:
        digest = canonical_json_hash(
            {
                "version": "reference-audit-v1",
                "plan": plan,
                "references": references,
                "independent": independent,
            }
        )
    except (TypeError, ValueError, RecursionError, OverflowError):
        digest = None
        issues.append({"position": 0, "reason": "noncanonical_input"})
    return {"passed": not issues, "issues": issues, "sha256": digest}
