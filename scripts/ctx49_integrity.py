"""Offline coverage of a formal main48-style run. No I/O or replay.

Call audit(n=item_count, arms=("baseline", "candidate"), repeats=3,
           slots=slots_json, rows=trials_jsonl, dispatches=dispatches_jsonl,
           requests=control_json["requests"]). Pass decoded lists in file order,
reject duplicate JSON keys when loading, use [] / {} for missing artifacts.
n, arms and repeats must come from the independent frozen plan. Arms are public
labels. A present trial always requires its earlier durable prepare record.

complete is a count of slots corroborated by all four sources, including
unsuccessful business answers. Missing evidence never shrinks the denominator.
first_prepared uses append order, first_started uses trial.dispatch (not
completion order or provider arrival). Each counts only full arm groups at
one ordinal and repetition. Neither proves successful provider billing.
The exports cannot authenticate provenance or detect coordinated rewriting.

Legacy exports carry no run_id/subject on individual records. For a scoped
export put both opaque labels on EVERY slot, dispatch and trial before the
trial digest is computed. One audit covers one run and one subject. The
requests map stays slot -> request hash. This checks internal consistency
only. Release additionally checks the frozen subject and recovered run.

Minimal slot observations need only task_passed and result_digest. If
attempt accounting is exported, all matched successful slots must contain
one successful model attempt and the three completeness flags below.
"""

import hashlib
import json
import re
from collections import Counter, defaultdict
from itertools import chain

_STATES = ("PENDING", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED")
_COMPLETE_FLAGS = (
    "model_attempt_collection_complete",
    "aggregate_tokens_complete",
    "aggregate_billing_complete",
)


def _check(ok):
    if not ok:
        raise ValueError("Inconsistent evaluation coverage")


def _index(value, limit):
    return type(value) is int and 0 <= value < limit


def _slot(value):
    _check(type(value) is str and value and value.strip() == value and value.isprintable())
    return value


def _key(value):
    _check(type(value) is str and re.fullmatch("[0-9a-f]{64}", value))
    return value


def _scope(record):
    if "run_id" not in record and "subject" not in record:
        return None
    return _slot(record.get("run_id")), _slot(record.get("subject"))


def check_trial_status(rows):
    """Optional execution status is all-or-none within a trial projection.

    A scored trial requires successful execution even when the answer failed.
    Slot status is separate: a durable trial can precede a slot commit.
    """
    if any("status" in row for row in rows):
        _check(all(row.get("status") == "SUCCEEDED" for row in rows))


def _has_attempt_evidence(obs):
    if "model_attempts" not in obs and not any(k in obs for k in _COMPLETE_FLAGS):
        return False
    # The formal CTX49 driver makes one answer call per read slot.
    attempts = obs.get("model_attempts")
    _check(all(obs.get(k) is True for k in _COMPLETE_FLAGS))
    _check(type(attempts) is list and len(attempts) == 1)
    _check(type(attempts[0]) is dict and attempts[0].get("attempt_status") == "SUCCEEDED")
    return True


def _digest(row):
    # Same representation as ctx43_panel.digest, without importing case modules.
    try:
        raw = json.dumps(
            row,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        return hashlib.sha256(raw.encode()).hexdigest()
    except (ValueError, TypeError, RecursionError):
        raise ValueError("Invalid evaluation receipt") from None


def _first(groups, arms):
    counts = dict.fromkeys(arms, 0)
    for group in groups.values():
        if len(group) == len(arms):
            counts[min(group, key=group.get)] += 1
    return counts


def audit(*, n, arms, repeats, slots, rows, dispatches, requests):
    """Return anonymous counts. Raise ValueError on contradictory evidence."""
    _check(type(n) is int and n > 0 and type(repeats) is int and repeats > 0)
    _check(type(arms) in (list, tuple) and len(arms) == 2)
    _check(all(type(a) is str and a in ("baseline", "candidate") for a in arms))
    _check(arms[0] != arms[1])
    planned = n * repeats * len(arms)
    for records in (slots, rows, dispatches):
        _check(type(records) is list and len(records) <= planned)
        _check(all(type(r) is dict for r in records))
    # Check even partial exports with no common slot, before skipping holes.
    _check(len({_scope(r) for r in chain(slots, dispatches, rows)}) <= 1)
    check_trial_status(rows)
    if requests is None:
        requests = {}
    _check(type(requests) is dict and len(requests) <= planned)

    def coordinate(r):
        i, a, j = r.get("ordinal"), r.get("arm"), r.get("rep")
        _check(_index(i, n) and _index(j, repeats) and type(a) is str and a in arms)
        return i, j, a

    native = {}
    states = Counter()
    for s in slots:
        sid = _slot(s.get("slot"))
        state = s.get("status")
        _check(sid not in native and type(state) is str and state in _STATES)
        native[sid] = s
        states[state] += 1

    # Injective even across partial exports with disjoint sets of slots.
    bindings = {}
    owners = {}

    def bind(sid, key):
        _check(bindings.setdefault(sid, key) == key and owners.setdefault(key, sid) == sid)

    for sid, key in requests.items():
        bind(_slot(sid), _key(key))

    prepared = defaultdict(dict)
    mapping = {}
    for position, d in enumerate(dispatches):
        sid = _slot(d.get("slot"))
        i, j, a = coordinate(d)
        _check(sid not in mapping and a not in prepared[i, j])
        bind(sid, _key(d.get("request_hash")))
        mapping[sid] = (i, j, a)
        prepared[i, j][a] = position

    _check(len(bindings.keys() | native.keys()) <= planned)
    started = defaultdict(dict)
    seen = set()
    sequences = set()
    attempt_modes = set()
    complete = passed = 0
    for r in rows:
        sid = _slot(r.get("slot"))
        i, j, a = coordinate(r)
        _check(sid not in seen and mapping.get(sid) == (i, j, a))
        _check(_key(r.get("request_hash")) == bindings[sid])
        seq = r.get("dispatch")
        _check(type(seq) is int and 1 <= seq <= len(dispatches) and seq not in sequences)
        _check(type(r.get("passed")) is bool)
        seen.add(sid)
        sequences.add(seq)
        started[i, j][a] = seq
        s = native.get(sid)
        if s is None or s["status"] != "SUCCEEDED":
            continue
        obs = s.get("obs")
        _check(type(obs) is dict and obs.get("task_passed") is r["passed"])
        attempt_modes.add(_has_attempt_evidence(obs))
        _check(len(attempt_modes) == 1)
        _check(_key(obs.get("result_digest")) == _digest(r))
        _check(s.get("code") is None)
        for pg, field in (("inputs", "input_tokens"), ("outputs", "output_tokens")):
            value = r.get(field)
            _check(type(value) is int and value > 0)
            _check(type(s.get(pg)) is int and s[pg] == value)
        if sid in requests:
            complete += 1
            passed += int(r["passed"])

    return {
        "planned": planned,
        "complete": complete,
        "missing": planned - complete,
        "passed": passed,
        "dispatches": len(mapping),
        "undispatched": planned - len(mapping),
        "prepared_without_trial": len(mapping) - len(seen),
        "trials": len(seen),
        "requests": len(requests),
        "slots": len(native),
        "states": {state: states[state] for state in _STATES},
        "first_prepared": _first(prepared, arms),
        "first_started": _first(started, arms),
    }
