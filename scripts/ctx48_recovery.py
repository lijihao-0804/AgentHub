"""Content-free reconciliation of one short-context evaluation batch.

Inputs are trusted projections from a single frozen plan, ledger and receipt
store. Cross-checking keys detects inconsistent claims, not forged provenance.
No dispatch, adoption, retry decision or ledger mutation occurs here.
"""

import re

_HASH = re.compile(r"[0-9a-f]{64}")
_ATTEMPT = {"request_hash", "status", "input_tokens", "output_tokens"}
_RECEIPT = {"request_hash", "passed", "limited"}


def _require(condition):
    if not condition:
        raise ValueError("Inconsistent evaluation accounting")


def _key(value):
    _require(type(value) is str and _HASH.fullmatch(value) is not None)
    return value


def _claims(rows, fields, allowed):
    _require(type(rows) is list and len(rows) <= len(allowed))
    seen = set()
    for row in rows:
        _require(type(row) is dict and all(type(k) is str for k in row) and row.keys() == fields)
        key = _key(row["request_hash"])
        _require(key in allowed and key not in seen)
        seen.add(key)
        yield key, row


def analyze(planned, attempts, receipts, *, window=8192, reserve=160):
    """Return disjoint counts and full-plan pass-rate bounds, never IDs.

    Complete means every planned request has a settled attempt and a receipt.
    A limited result is observed and failed. Every missing result contributes
    only to the upper bound, irrespective of whether dispatch was possible.
    Input must leave the entire output reserve free, even for a short reply.
    """
    _require(type(window) is int and 1 < window <= 8192)
    _require(type(reserve) is int and 1 <= reserve <= 160 and reserve < window)
    input_limit = window - reserve
    _require(type(planned) is list and bool(planned))
    plan = {_key(key) for key in planned}
    total = len(plan)
    _require(total == len(planned))
    settled = set()
    reserved = 0
    for key, row in _claims(attempts, _ATTEMPT, plan):
        status = row["status"]
        incoming, outgoing = row["input_tokens"], row["output_tokens"]
        _require(type(status) is str)
        if status == "RESERVED_OR_UNKNOWN":
            _require(incoming is None and outgoing is None)
            reserved += 1
        else:
            _require(status == "SETTLED_ESTIMATE")
            _require(type(incoming) is int and 1 <= incoming <= input_limit)
            _require(type(outgoing) is int and 1 <= outgoing <= reserve)
            settled.add(key)

    passed = limited = failed = 0
    for _, row in _claims(receipts, _RECEIPT, settled):
        ok, truncated = row["passed"], row["limited"]
        _require(type(ok) is bool and type(truncated) is bool and not (ok and truncated))
        if truncated:
            limited += 1
        elif ok:
            passed += 1
        else:
            failed += 1

    observed = passed + limited + failed
    missing = total - observed
    return {
        "planned": total,
        "unreserved": total - reserved - len(settled),
        "reserved_or_unknown": reserved,
        "settled_without_receipt": len(settled) - observed,
        "limited": limited,
        "passed": passed,
        "failed": failed,
        "complete": missing == 0,
        "lower": passed / total,
        "upper": (passed + missing) / total,
    }
