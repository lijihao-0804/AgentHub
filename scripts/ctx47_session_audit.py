"""CTX47 mainline protocol and independent audit checkpoints.

Allocate a fresh trusted Scope per owner/thread/snapshot/run and arm/ordinal/rep.
Never derive identity or target from replay rows. Use play(total_turns=8) once
per turn including local decisions. All routes retain a scoped wire and
sha256(scope.ref("turn:N").encode()). Model wires use the actual request digest.
Call verify_episode(study="ctx47", scope=..., target=...) before key disposal.
It checks ownership, order, route accounting, write at 7 and confirmation at 8.
It cannot authenticate wire suffixes, arm labels or historical provider usage.

For admission, pin receipt_digest on each ORIGINAL finalized row (including
rep), after independently matching transport usage and decision route. Keep
these eight pins outside replay data under the trusted run coordinates.
Call audit_session with those pins and one shared single-writer set across
all arms/users. Never regenerate pins from replay. Rechecks use a fresh set
for a whole new audit pass. No evidence of absent deleted writes or vendor
billing can be inferred from a final SQLite snapshot or self-reported rows.
"""

import json
from hashlib import sha256
from math import isfinite

from scripts.ctx45_long_reconcile import ReconciliationError, _require, verify_episode


def validate_routes(rows):
    """Additional CTX47 checks inside the legacy reconciliation error boundary."""
    for turn, row in enumerate(rows, 1):
        _require(type(row) is dict, "invalid_receipt", turn)
        route = row.get("route")
        _require(
            type(route) is str and route in ("model", "conflict", "local"), "invalid_route", turn
        )
        model = route == "model"
        for key in ("input_tokens", "output_tokens"):
            n = row.get(key)
            _require(type(n) is int and (n > 0 if model else n == 0), "invalid_usage", turn)
        cache = row["cached_tokens"]
        _require(
            cache is None or (type(cache) is int and 0 <= cache <= row["input_tokens"]),
            "invalid_cache",
            turn,
        )
        cost = row.get("cost_cny")
        _require(
            type(cost) in (float, int) and isfinite(cost) and (cost > 0 if model else cost == 0),
            "invalid_cost",
            turn,
        )
        for key in ("model_ms", "first_ms", "elapsed_ms"):
            if key not in row:
                continue
            value = row[key]
            if key == "first_ms" and value is None:
                continue
            _require(
                type(value) in (float, int)
                and isfinite(value)
                and value >= 0
                and (model or key == "elapsed_ms" or value == 0),
                "invalid_latency",
                turn,
            )
        if "elapsed_ms" in row:
            _require(
                max(row.get("model_ms", 0), row.get("first_ms") or 0) <= row["elapsed_ms"],
                "invalid_latency",
                turn,
            )


def receipt_digest(row):
    """Pin the full JSON receipt without retaining its contents."""
    try:
        raw = json.dumps(row, sort_keys=True, allow_nan=False, separators=(",", ":"))
        return sha256(b"ctx47/receipt/v1\0" + raw.encode()).hexdigest()
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise ReconciliationError("invalid_receipt") from None


def audit_session(path, *, rows, scope, target, pins, seen_requests):
    """Admit once, updating the caller's request index only after every check."""
    report = verify_episode(path, study="ctx47", rows=rows, scope=scope, target=target)
    _require(type(pins) in (list, tuple) and len(pins) == 8, "invalid_pins")
    _require(type(seen_requests) is set, "invalid_index")
    for turn, (row, pin) in enumerate(zip(rows, pins, strict=True), 1):
        _require(type(pin) is str and receipt_digest(row) == pin, "receipt_mismatch", turn)
        _require(row["request_hash"] not in seen_requests, "duplicate_request", turn)
    seen_requests.update(row["request_hash"] for row in rows)
    return {**report, "model_calls": sum(row["route"] == "model" for row in rows)}
