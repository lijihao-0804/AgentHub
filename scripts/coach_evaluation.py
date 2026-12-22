"""Offline Coach gates. Run python scripts/coach_evaluation.py [file|-].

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
content and secrets out of exports.

Independent v2 input (one sample per stage, no v1 sections required):
{"schema_version":2,"source":"observed","turns":[...],"replay":{},"denial":{},"resume":{}}
See the three_turns fixture for all fields. Each turn contains site and platform
objects joined on subject, conversation_id, thread_id, turn_id, run_id (stable
UUID aliases) and client_token (stable 32 lowercase hex alias). Site IDs come
from saved owner bindings and stream headers. Platform IDs come independently
from Coach binding, Turn and Run records. Site counts are final per-request
totals after retries. Platform usage sums successful live model calls per Run.

replay repeats site identity, request_id and token from an actual successful
same-input retry. Report additional quota_debits, settlements, runs and model
calls as deltas. denial targets an existing Run with a different valid subject
and also probes the same Run under a different owned conversation. resume records
the disconnected Run, last received sequence, requested cursor, returned ordered
sequences through terminal and comparison with the authoritative final answer.
Use collector-side comparisons for same_input and final_matches, never send text.
Score one frozen Coach version per sample, one generation and no tools per turn.
The three probes may target different turns. Legacy offline exports have only
the final assistant message count. The host verifier additionally requires
extra_assistant_messages and replay.final_matches from the site. This is a
deterministic integrity gate, not a blind teaching score.
"""

import json
import re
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


def _request_id(row):
    value = row["request_id"]
    if not isinstance(value, str) or not 0 < len(value) <= 128 or value != value.strip():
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
    if len(set(subjects) | set(subjects.values()) | set(owners) | threads) != (
        2 * len(subjects) + 2 * len(owners)
    ):
        errors["identity_collision"] += 1

    covered = set()
    for row in data["probes"]:
        actor = _uuid(row, "actor_id")
        conversation = _uuid(row, "conversation_id")
        resource = row["resource"]
        if actor not in subjects or actor == owners[conversation] or resource not in RESOURCES:
            errors["invalid_probe"] += 1
            continue
        if ("actor_subject" in row and row["actor_subject"] != subjects[actor]) or (
            "owner_id" in row and row["owner_id"] != owners[conversation]
        ):
            errors["invalid_probe"] += 1
        if (resource != "put" or "owner_status" in row) and _count(row, "owner_status") != 200:
            errors["missing_positive_control"] += 1
        denied = (404,) if resource == "put" else (403, 404)
        if _count(row, "status") not in denied or row["disclosed"] is not False:
            errors["access_violation"] += 1
        probe = (actor, conversation, resource)
        if probe in covered:
            errors["duplicate_probe"] += 1
        covered.add(probe)
    missing = len(owners) * (len(subjects) - 1) * len(RESOURCES) - len(covered)
    if missing > 0:
        errors["missing_probes"] += missing
    return owners, subjects


def _consistent_usage(run):
    # Optional raw GET columns must agree with the normalized export.
    counts = {
        "total_tokens": _count(run, "input_tokens") + _count(run, "output_tokens"),
        "total_input_tokens": run["input_tokens"],
        "total_output_tokens": run["output_tokens"],
        "model_step_count": _count(run, "model_steps"),
        "tool_call_count": _count(run, "tool_calls") if "tool_calls" in run else 0,
    }
    return all(_count(run, k) == value for k, value in counts.items() if k in run)


def _verified_run(run, problem):
    _uuid(run, "agent_version_id")
    return (
        run["status"] == "SUCCEEDED"
        and run["provider_mode"] == "live"
        and run.get("failure_code") is None
        and _consistent_usage(run)
        and _count(run, "model_steps") > 0
        and _count(run, "input_tokens") > 0
        and _count(run, "output_tokens") > 0
        and _count(run, "tool_calls") == 1
        and run["tool_name"] == "get_problem"
        and _count(run, "tool_problem_id") == problem
    )


def _baseline(data, owners, subjects, errors):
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
        request = _request_id(row)
        key = (user, request)
        if key in seen:
            errors["duplicate_request"] += 1
        seen.add(key)
        conversation = _uuid(row, "conversation_id")
        if owners[conversation] != user or row.get("subject", subjects[user]) != subjects[user]:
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
            if (
                run is None
                or not _verified_run(run, problem)
                or run.get("subject", subjects[user]) != subjects[user]
                or run.get("user_id", user) != user
                or run.get("conversation_id", conversation) != conversation
                or run.get("request_id", request) != request
            ):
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


def _turn_key(row):
    token = row["client_token"]
    if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{32}", token):
        raise ValueError
    return (
        _uuid(row, "subject"),
        _uuid(row, "conversation_id"),
        _uuid(row, "thread_id"),
        _uuid(row, "turn_id"),
        _uuid(row, "run_id"),
        token,
    )


def _turns(data, synthetic):
    turns = data["turns"]
    if not isinstance(turns, list) or len(turns) != 3:
        raise ValueError
    errors = Counter()
    keys = []
    requests = {}
    totals = Counter()
    versions = set()
    for sequence, turn in enumerate(turns, 1):
        site, platform = turn["site"], turn["platform"]
        key = _turn_key(site)
        keys.append(key)
        request = _request_id(site)
        requests[request] = key
        if key != _turn_key(platform) or site["backend"] != "agenthub":
            errors["wrong_binding"] += 1
        if any(_count(site, k) != 1 for k in ("settlements", "quota_debits", "assistant_messages")):
            errors["settlement"] += 1
        version = _uuid(platform, "agent_version_id")
        versions.add(version)
        if (
            site.get("agent_version_id", version) != version
            or platform.get("request_id", request) != request
            or any(_count(r, "sequence") != sequence for r in (site, platform) if "sequence" in r)
        ):
            errors["wrong_binding"] += 1
        if (
            platform["status"] != "SUCCEEDED"
            or platform["provider_mode"] != "live"
            or platform.get("failure_code") is not None
            or not _consistent_usage(platform)
            or _count(platform, "model_steps") != 1
            or ("tool_calls" in platform and _count(platform, "tool_calls") != 0)
        ):
            errors["unverified_run"] += 1
        for field in ("model_steps", "input_tokens", "output_tokens"):
            value = _count(platform, field)
            if not value:
                errors["missing_usage"] += 1
            totals[field] += value

    subject, conversation, thread = keys[0][:3]
    if len(versions) != 1:
        errors["version_changed"] += 1
    if any(k[:3] != (subject, conversation, thread) for k in keys):
        errors["identity_changed"] += 1
    if len(requests) != 3 or any(len({k[i] for k in keys}) != 3 for i in (3, 4, 5)):
        errors["duplicate_turn"] += 1
    replay = data["replay"]
    if (
        _turn_key(replay) != requests[_request_id(replay)]
        or replay["same_input"] is not True
        or ("final_matches" in replay and replay["final_matches"] is not True)
        or ("extra_assistant_messages" in replay and _count(replay, "extra_assistant_messages"))
        or _count(replay, "status") != 200
        or any(
            _count(replay, k)
            for k in ("extra_quota_debits", "extra_settlements", "extra_runs", "extra_model_calls")
        )
    ):
        errors["replay"] += 1

    denial = data["denial"]
    resume = data["resume"]
    by_run = {key[4]: key for key in keys}
    for probe in (denial, resume):
        if ("subject" in probe and probe["subject"] != subject) or (
            "thread_id" in probe and probe["thread_id"] != thread
        ):
            errors["wrong_binding"] += 1
        key = by_run.get(_uuid(probe, "run_id"))
        if key and (
            probe.get("turn_id", key[3]) != key[3]
            or probe.get("client_token", key[5]) != key[5]
            or ("request_id" in probe and requests.get(_request_id(probe)) != key)
        ):
            errors["wrong_binding"] += 1
    run_ids = set(by_run)
    identities = [
        subject,
        conversation,
        thread,
        denial["other_subject"],
        denial["other_conversation_id"],
        *(k[3] for k in keys),
        *run_ids,
        *versions,
    ]
    if len(set(identities)) != len(identities):
        errors["identity_collision"] += 1
    if (
        _uuid(denial, "run_id") not in run_ids
        or _uuid(denial, "conversation_id") != conversation
        or _uuid(denial, "other_subject") == subject
        or _uuid(denial, "other_conversation_id") == conversation
        or _count(denial, "owner_status") != 200
        or _count(denial, "other_subject_status") != 404
        or _count(denial, "other_conversation_status") != 404
        or denial["disclosed"] is not False
    ):
        errors["denial"] += 1

    cursor = _count(resume, "after_sequence")
    sequences = resume["sequences"]
    if (
        _uuid(resume, "run_id") not in run_ids
        or _uuid(resume, "returned_run_id") != resume["run_id"]
        or _uuid(resume, "conversation_id") != conversation
        or _count(resume, "status") != 200
        or resume["disconnected"] is not True
        or not cursor
        or cursor != _count(resume, "last_sequence")
        or not isinstance(sequences, list)
        or not sequences
        or any(type(n) is not int for n in sequences)
        or any(a >= b for a, b in zip([cursor, *sequences[:-1]], sequences, strict=True))
        or sequences[-1] != _count(resume, "terminal_sequence")
        or resume["final_matches"] is not True
    ):
        errors["resume"] += 1
    return {
        "passed": not errors,
        "synthetic": synthetic,
        "turns": 3,
        **totals,
        "errors": dict(errors),
    }


def evaluate(data, *, synthetic=False):
    """Return an aggregate report. Invalid or incomplete input always fails closed."""
    errors = Counter()
    try:
        version = _count(data, "schema_version")
        if data["source"] != ("synthetic" if synthetic else "observed"):
            raise ValueError
        if version == 2:
            return _turns(data, synthetic)
        if version != 1:
            raise ValueError
        for section in ("bindings", "probes", "requests", "runs"):
            if not isinstance(data[section], list):
                raise ValueError
        owners, subjects = _identity(data, errors)
        verified, fallbacks = _baseline(data, owners, subjects, errors)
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
