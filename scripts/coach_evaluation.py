"""Offline Hot100 phase-one gate. Run python scripts/coach_evaluation.py [file|-].

UTF-8 JSON v1 (see tests/unit/test_coach_evaluation.py for a synthetic fixture).
Use --synthetic before the path for fixtures. Default requires source="observed".
Exit 0 passes the selected mode, 1 fails evidence checks, 2 rejects input.
Only aggregate counts and fixed reason codes are emitted.

* bindings: one row per site conversation. user_id is a stable UUID pseudonym
  independent of subject. Record thread_id and replay_thread_id from two successful
  owner PUTs for the returned conversation_id. All IDs except request_id are UUIDs.
* probes: for each conversation and each other fixture user, record actor_id,
  conversation_id, resource (put/message/run/tool), status and disclosed (boolean,
  including error payloads). For reads, owner_status must show a successful control
  read of that same existing object. Probe through the applicable service boundary.
* requests: one final site ledger snapshot per (user_id, request_id), after any
  retries. settlements, quota_debits and assistant_messages are persisted totals,
  not deltas. backend is the final answer source (agenthub or local_fallback).
  run_id is the answering Run, explicitly null for fallback. hint_verified means
  the site's existing hint validator accepted the answer for problem_id.
* runs: independent platform export scoped to answering Runs only. Include
  agent_version_id, status, provider_mode ("live" excludes mocks and replay),
  successful model_steps, input_tokens, output_tokens,
  tool_calls and the successful tool_name and tool_problem_id from the trace.
  The legacy hint Run need not belong to a new Coach Thread.

Collectors must establish provenance and completeness before redaction. This checks
internal consistency, cannot authenticate JSON or prove provider billing. Keep raw
content and secrets out of exports. Extend via a new schema version for turn data.
"""

import json
import sys
from collections import Counter
from pathlib import Path
from uuid import UUID

RESOURCES = ("put", "message", "run", "tool")


def _uuid(row, key):
    value = row[key]
    if not isinstance(value, str) or not UUID(value).int or str(UUID(value)) != value:
        raise ValueError
    return value


def _count(row, key):
    value = row[key]
    if type(value) is not int or value < 0:
        raise ValueError
    return value


def _identity(data, errors):
    subjects = {}
    owners = {}
    threads = set()
    for row in data["bindings"]:
        user = _uuid(row, "user_id")
        subject = _uuid(row, "subject")
        conversation = _uuid(row, "conversation_id")
        thread = _uuid(row, "thread_id")
        if subjects.setdefault(user, subject) != subject:
            errors["subject_changed"] += 1
        if conversation in owners or thread in threads:
            errors["binding_collision"] += 1
        if thread != _uuid(row, "replay_thread_id"):
            errors["put_not_idempotent"] += 1
        owners[conversation] = user
        threads.add(thread)
    if len(subjects) < 2 or len(set(subjects.values())) != len(subjects):
        errors["insufficient_isolation"] += 1

    covered = set()
    for row in data["probes"]:
        actor = _uuid(row, "actor_id")
        conversation = _uuid(row, "conversation_id")
        resource = row["resource"]
        if actor not in subjects or actor == owners[conversation] or resource not in RESOURCES:
            errors["invalid_probe"] += 1
            continue
        if resource != "put" and _count(row, "owner_status") != 200:
            errors["missing_positive_control"] += 1
        denied = (404,) if resource == "put" else (403, 404)
        if _count(row, "status") not in denied or row["disclosed"] is not False:
            errors["access_violation"] += 1
        covered.add((actor, conversation, resource))
    missing = len(owners) * (len(subjects) - 1) * len(RESOURCES) - len(covered)
    if missing > 0:
        errors["missing_probes"] += missing
    return owners


def _verified_run(run, problem):
    _uuid(run, "agent_version_id")
    return (
        run["status"] == "SUCCEEDED"
        and run["provider_mode"] == "live"
        and _count(run, "model_steps") > 0
        and _count(run, "input_tokens") > 0
        and _count(run, "output_tokens") > 0
        and _count(run, "tool_calls") == 1
        and run["tool_name"] == "get_problem"
        and _count(run, "tool_problem_id") == problem
    )


def _baseline(data, owners, errors):
    runs = {}
    for run in data["runs"]:
        key = _uuid(run, "run_id")
        if key in runs:
            errors["duplicate_run"] += 1
        runs[key] = run

    seen = set()
    verified = fallbacks = baseline = 0
    for row in data["requests"]:
        user = _uuid(row, "user_id")
        request = row["request_id"]
        if not isinstance(request, str) or not request.strip() or len(request) > 128:
            raise ValueError
        key = (user, request)
        if key in seen:
            errors["duplicate_request"] += 1
        seen.add(key)
        if owners[_uuid(row, "conversation_id")] != user:
            errors["owner_mismatch"] += 1
        for field in ("settlements", "quota_debits", "assistant_messages"):
            if _count(row, field) != 1:
                errors[field] += 1
        problem = _count(row, "problem_id")
        if not problem or row["hint_verified"] is not True:
            errors["invalid_hint"] += 1
            continue
        if row["backend"] == "local_fallback" and row["run_id"] is None:
            fallbacks += 1
        elif row["backend"] == "agenthub":
            run = runs.pop(_uuid(row, "run_id"), None)
            if run is None or not _verified_run(run, problem):
                errors["unverified_run"] += 1
            else:
                verified += 1
                baseline += problem == 146
        else:
            errors["ambiguous_backend"] += 1
    if runs:
        errors["unmatched_runs"] += len(runs)
    if not baseline:
        errors["missing_platform_146"] += 1
    return verified, fallbacks


def evaluate(data, *, synthetic=False):
    """Return an aggregate report. Invalid or incomplete input always fails closed."""
    errors = Counter()
    try:
        if _count(data, "schema_version") != 1:
            raise ValueError
        if data["source"] != ("synthetic" if synthetic else "observed"):
            raise ValueError
        for section in ("bindings", "probes", "requests", "runs"):
            if not isinstance(data[section], list):
                raise ValueError
        owners = _identity(data, errors)
        verified, fallbacks = _baseline(data, owners, errors)
    except (KeyError, ValueError, TypeError):
        return {"passed": False, "errors": {"invalid_evidence": 1}}
    return {
        "passed": not errors,
        "synthetic": synthetic,
        "conversations": len(owners),
        "probes": len(data["probes"]),
        "requests": len(data["requests"]),
        "verified_runs": verified,
        "local_fallbacks": fallbacks,
        "errors": dict(errors),
    }


def _reject_constant(_value):
    raise ValueError


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def main(args):
    synthetic = args[:1] == ["--synthetic"]
    if synthetic:
        args = args[1:]
    try:
        if len(args) > 1:
            raise ValueError
        raw = sys.stdin.buffer.read() if not args or args == ["-"] else Path(args[0]).read_bytes()
        data = json.loads(
            raw.decode("utf-8-sig"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
        report = evaluate(data, synthetic=synthetic)
    except (OSError, ValueError, RecursionError):
        print(json.dumps({"passed": False, "errors": {"invalid_input": 1}}))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
