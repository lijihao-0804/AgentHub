"""python -m scripts.coach_receipts < receipts.json (on the AH host only).

Use a dedicated synthetic thread with exactly three finished single-generation
turns. After a real IF retry supply UTF-8 JSON with these four fields:
  site: three v2 site objects, in order, with actual IDs, not aliases.
    Each contains the first seven replay fields below plus backend="agenthub",
    settlements=1, quota_debits=1 and assistant_messages=1.
  replay: subject, conversation_id, thread_id, turn_id, run_id, client_token,
    request_id, same_input=true, status=200, extra_quota_debits=0, extra_settlements=0.
    Optional v2 extra_runs=0 and extra_model_calls=0 are recomputed from AH.
    For host verification include final_matches=true (same IF final on retry)
    and extra_assistant_messages=0. Old exports support offline checks only.
  other_subject: another synthetic user's UUID with an active Coach binding.
  other_conversation_id: a second active conversation owned by the first user.
Use the service environment (AGENTHUB_DATABASE_URL and AGENTHUB_COACH_{TOKEN,
WORKSPACE_ID,ACTOR_ID,AGENT_ID,VERSION_ID,SPEC_HASH}). Only aggregate results go to stdout.

Counts measure persisted excess over one Run and MODEL per original turn.
They cannot prove billing, unrecorded provider attempts or the IF retry itself.
Disconnect probes exercise historical SSE, never an in-flight generation.
For an AH snapshot both cross-scope status and SSE reads must be denied.
"""

import codecs
import io
import json
import os
import re
import sys
from uuid import UUID, uuid4

import httpx
from sqlalchemy import create_engine, make_url, text

from scripts import coach_evaluation as gate
from scripts.coach_probe import _public_answer

_ROOT = "http://127.0.0.1:18084/api/v1/coach/conversations/"
_KEY = {
    "subject",
    "conversation_id",
    "thread_id",
    "turn_id",
    "run_id",
    "client_token",
    "request_id",
}
_SITE = _KEY | {"backend", "settlements", "quota_debits", "assistant_messages"}
_REPLAY = _KEY | {"same_input", "status", "extra_quota_debits", "extra_settlements"}


def require(ok):
    if not ok:
        raise ValueError


def decode(raw):
    return json.loads(
        raw, object_pairs_hook=gate._unique_object, parse_constant=gate._reject_constant
    )


def parse(raw):
    require(len(raw) <= 65536)
    data = decode(raw.decode("utf-8-sig"))
    _validate(data)
    return data


def _validate(data):
    require(set(data) == {"site", "replay", "other_subject", "other_conversation_id"})
    rows, replay = data["site"], data["replay"]
    require(isinstance(rows, list) and len(rows) == 3)
    fields = set(replay) - {"final_matches", "extra_assistant_messages"}
    require(fields in (_REPLAY, _REPLAY | {"extra_runs", "extra_model_calls"}))
    require("final_matches" not in replay or replay["final_matches"] is True)
    require(all(gate._count(replay, k) == 0 for k in set(replay) - _REPLAY - {"final_matches"}))
    keys = [gate._turn_key(row) for row in rows]
    require(len({k[:3] for k in keys}) == 1)
    require(all(len({k[i] for k in keys}) == 3 for i in (3, 4, 5)))
    require(gate._uuid(data, "other_subject") != keys[0][0])
    require(gate._uuid(data, "other_conversation_id") != keys[0][1])
    for row in rows:
        require(set(row) == _SITE and row["backend"] == "agenthub")
        require(all(gate._count(row, k) == 1 for k in _SITE - _KEY - {"backend"}))
    require(len({gate._request_id(row) for row in rows}) == 3)
    require(any(all(row[k] == replay[k] for k in _KEY) for row in rows))
    require(replay["same_input"] is True and gate._count(replay, "status") == 200)
    require(all(gate._count(replay, k) == 0 for k in ("extra_quota_debits", "extra_settlements")))


# Count the whole thread independently of the join. A missing reverse pointer
# or extra failed Run must not disappear behind the successful rows.
_ROWS = text("""
SELECT b.subject_id AS subject, b.conversation_id, b.thread_id, t.id AS turn_id,
       t.client_token, t.sequence, r.id AS run_id, r.agent_version_id, r.status,
       r.final_output, r.model_step_count, r.total_input_tokens, r.total_output_tokens,
       r.total_tokens, r.resolved_spec_hash,
       s.status AS step_status, s.kind, s.safe_metadata,
       EXISTS (SELECT 1 FROM coach_bindings peer
         JOIN agent_threads p ON p.id=peer.thread_id AND p.workspace_id=peer.workspace_id
          AND p.created_by=peer.actor_id AND p.agent_id=peer.agent_id
         WHERE peer.workspace_id=b.workspace_id AND peer.actor_id=b.actor_id
          AND peer.agent_id=b.agent_id AND peer.subject_id=:other_subject
          AND peer.subject_id<>b.subject_id AND peer.revoked_at IS NULL) AS peer_bound,
       (SELECT jsonb_agg(jsonb_build_array(e.sequence,e.event_type,e.event_id)
                         ORDER BY e.sequence)
          FROM agent_run_events e WHERE e.agent_run_id=r.id
           AND e.workspace_id=r.workspace_id) AS event_keys,
       (SELECT count(*) FROM agent_runs x WHERE x.thread_id=b.thread_id) AS runs,
       (SELECT count(*) FROM run_steps m JOIN agent_runs a ON a.id=m.agent_run_id
        WHERE a.thread_id=b.thread_id AND m.kind IN ('MODEL','AUXILIARY_MODEL')) AS calls,
       (SELECT count(*) FROM thread_turns x WHERE x.thread_id=b.thread_id) AS turns
FROM coach_bindings b
JOIN agent_threads h ON h.id=b.thread_id AND h.workspace_id=b.workspace_id
 AND h.agent_id=b.agent_id AND h.created_by=b.actor_id
JOIN thread_turns t ON t.thread_id=h.id AND t.workspace_id=h.workspace_id
JOIN coach_requests q ON q.workspace_id=h.workspace_id AND q.thread_id=h.id
 AND q.client_token=t.client_token
JOIN agent_runs r ON r.id=t.agent_run_id AND r.thread_turn_id=t.id
 AND r.thread_id=h.id AND r.workspace_id=h.workspace_id AND r.created_by=b.actor_id
 AND r.agent_version_id=t.agent_version_id AND r.input_text=t.user_input
JOIN agent_versions v ON v.id=r.agent_version_id AND v.agent_id=h.agent_id
 AND v.workspace_id=h.workspace_id AND v.resolved_spec_hash=r.resolved_spec_hash
JOIN run_steps s ON s.agent_run_id=r.id AND s.workspace_id=r.workspace_id
 AND s.kind IN ('MODEL','AUXILIARY_MODEL')
WHERE b.workspace_id=:workspace AND b.actor_id=:actor AND b.agent_id=:agent
 AND b.subject_id=:subject AND b.conversation_id=:conversation AND b.thread_id=:thread
 AND b.revoked_at IS NULL AND NOT t.legacy_recovery_required AND NOT r.is_evaluation
 AND r.completed_at IS NOT NULL AND r.tool_call_count=0 AND r.failure_code IS NULL
 AND r.total_tokens=r.total_input_tokens+r.total_output_tokens
 AND EXISTS (SELECT 1 FROM agent_run_events e WHERE e.agent_run_id=r.id
             AND e.workspace_id=r.workspace_id AND e.event_type='run.completed'
             AND e.payload=jsonb_build_object('status','SUCCEEDED','output',r.final_output,
                        'model_step_count',1,'tool_call_count',0))
 AND NOT EXISTS (SELECT 1 FROM run_steps x WHERE x.agent_run_id=r.id
                  AND x.kind IN ('TOOL_PROPOSAL','TOOL_EXECUTE','ACTION'))
 AND EXISTS (
   SELECT 1 FROM jsonb_array_elements(
     jsonb_build_array(v.resolved_spec->'model') ||
     coalesce(v.resolved_spec->'model'->'fallback_profiles', '[]'::jsonb)
   ) AS route(profile)
   WHERE route.profile->>'provider'=s.safe_metadata->>'provider'
     AND route.profile->>'model'=s.safe_metadata->>'model')
 AND EXISTS (SELECT 1 FROM coach_bindings alt JOIN agent_threads a ON a.id=alt.thread_id
   AND a.workspace_id=alt.workspace_id AND a.created_by=alt.actor_id AND a.agent_id=alt.agent_id
   WHERE alt.workspace_id=b.workspace_id
   AND alt.agent_id=b.agent_id AND alt.actor_id=b.actor_id AND alt.subject_id=b.subject_id
   AND alt.conversation_id=:other AND alt.revoked_at IS NULL)
ORDER BY t.sequence
""")


def read_rows(data):
    first = data["site"][0]
    params = {
        k: UUID(os.environ[f"AGENTHUB_COACH_{k.upper()}_ID"])
        for k in ("workspace", "actor", "agent")
    }
    params.update(
        subject=UUID(first["subject"]),
        conversation=UUID(first["conversation_id"]),
        thread=UUID(first["thread_id"]),
        other=UUID(data["other_conversation_id"]),
        other_subject=UUID(data["other_subject"]) if "other_subject" in data else None,
    )
    url = make_url(os.environ["AGENTHUB_DATABASE_URL"])
    require(url.get_backend_name() == "postgresql")
    engine = create_engine(url.set(drivername="postgresql+psycopg"), hide_parameters=True)
    try:
        with engine.connect() as db:
            db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            return db.execute(_ROWS, params).mappings().all()
    finally:
        engine.dispose()


def _check_snapshot(rows):
    """Require the positive control and frozen service configuration before HTTP."""
    version = os.environ["AGENTHUB_COACH_VERSION_ID"].lower()
    spec_hash = os.environ["AGENTHUB_COACH_SPEC_HASH"]
    require(re.fullmatch("[0-9a-f]{64}", spec_hash))
    require(len(rows) == 3)
    seen = set()
    for row in rows:
        require(row["peer_bound"] is True)
        require(str(row["agent_version_id"]) == version and row["resolved_spec_hash"] == spec_hash)
        events = row["event_keys"]
        require(events and events[0][1] == "run.started" and events[-1][1] == "run.completed")
        previous = 0
        for i, (sequence, kind, event_id) in enumerate(events):
            require(type(sequence) is int and sequence > previous)
            require(isinstance(event_id, str) and event_id.strip() and event_id not in seen)
            if 0 < i < len(events) - 1:
                require(not kind.startswith(("run.", "tool.", "approval.")))
            previous = sequence
            seen.add(event_id)


def platform(row):
    meta = row["safe_metadata"]
    require(all(gate._count(row, k) == 3 for k in ("runs", "turns", "calls")))
    require(gate._count(row, "model_step_count") == 1)
    require(row["kind"] == "MODEL" and row["step_status"] == row["status"] == "SUCCEEDED")
    require(row.get("failure_code") is None)
    require("tool_call_count" not in row or gate._count(row, "tool_call_count") == 0)
    require("tool_count" not in meta or gate._count(meta, "tool_count") == 0)
    require("model_round" not in meta or gate._count(meta, "model_round") == 1)
    require(meta["usage_source"] == "generation" and _public_answer(row["final_output"]))
    for field in ("provider", "model"):
        name = meta[field].strip().lower()
        require(name and not re.search(r"mock|stub|fake|replay|synthetic|dummy|\btest\b", name))
    usage = {k: gate._count(meta, k) for k in ("input_tokens", "output_tokens")}
    require(all(value and value == gate._count(row, "total_" + k) for k, value in usage.items()))
    if meta.get("cached_tokens") is not None:
        require(gate._count(meta, "cached_tokens") <= usage["input_tokens"])
    for source in (meta, row):
        if "total_tokens" in source:
            require(gate._count(source, "total_tokens") == sum(usage.values()))
    return {
        **{k: str(row[k]) for k in _KEY - {"request_id"}},
        "agent_version_id": str(row["agent_version_id"]),
        "sequence": gate._count(row, "sequence"),
        "status": row["status"],
        "provider_mode": "live",
        "model_steps": row["model_step_count"],
        **usage,
    }


def _sse_lines(response):
    # httpx.iter_lines also splits JSON strings on NEL, LS and PS and
    # silently replaces malformed UTF-8. SSE only uses CR, LF and CRLF.
    decoder = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8-sig")(), True)
    pending = ""
    for chunk in response.iter_bytes():
        lines = (pending + decoder.decode(chunk)).split("\n")
        pending = lines.pop()
        yield from lines
    tail = pending + decoder.decode(b"", final=True)
    if tail:
        yield tail.removesuffix("\n")


def frames(response, run):
    require(response.status_code == 200)
    require(response.headers["content-type"].split(";")[0] == "text/event-stream")
    name = payload = None
    for line in _sse_lines(response):
        if line.startswith(":"):
            continue
        if not line:
            if name is None and payload is None:
                continue
            require(name and payload["type"] == name and payload["run_id"] == run)
            require(gate._count(payload, "sequence") > 0)
            yield payload
            name = payload = None
        elif line.startswith("event: ") and name is None:
            name = line[7:]
        elif line.startswith("data: ") and payload is None:
            payload = decode(line[6:])
        else:
            raise ValueError
    require(name is None and payload is None)


def _require_denied(client, path, subject, code, message):
    rid = str(uuid4())
    headers = {"X-Coach-Subject": subject, "X-Request-ID": rid}
    with client.stream("GET", path, headers=headers) as response:
        require(response.status_code == 404)
        require(
            decode(response.read())
            == {"error": {"code": code, "message": message, "request_id": rid}}
        )
        return response.status_code


def probe(client, data, row):
    item = data["replay"]
    run, conv = item["run_id"], item["conversation_id"]
    path = f"{conv}/runs/{run}"
    headers = {"X-Coach-Subject": item["subject"]}
    owner = client.get(path, headers=headers)
    body = decode(owner.content)
    require(owner.status_code == 200 and body["id"] == run and body["status"] == "SUCCEEDED")
    require(body["thread_id"] == item["thread_id"] and body["final_output"] == row["final_output"])
    require(body["agent_version_id"] == str(row["agent_version_id"]))
    if "event_keys" in row:
        require(body["failure_code"] is None and gate._count(body, "tool_call_count") == 0)
        for key in (
            "model_step_count",
            "total_input_tokens",
            "total_output_tokens",
            "total_tokens",
        ):
            require(gate._count(body, key) == gate._count(row, key))
    denial = dict(
        run_id=run,
        conversation_id=conv,
        owner_status=owner.status_code,
        other_subject=data["other_subject"],
        other_conversation_id=data["other_conversation_id"],
    )
    for field, subject, conversation, code, message in (
        (
            "other_subject_status",
            data["other_subject"],
            conv,
            "THREAD_NOT_FOUND",
            "The thread was not found.",
        ),
        (
            "other_conversation_status",
            item["subject"],
            data["other_conversation_id"],
            "AGENT_RUN_NOT_FOUND",
            "The agent run was not found.",
        ),
    ):
        target = f"{conversation}/runs/{run}"
        denial[field] = _require_denied(client, target, subject, code, message)
        if "event_keys" in row:
            _require_denied(client, target + "/stream?after_sequence=0", subject, code, message)
    denial["disclosed"] = False
    with client.stream("GET", path + "/stream?after_sequence=0", headers=headers) as first:
        event = next(frames(first, run))
        require(event["type"] == "run.started")
        cursor = event["sequence"]
    with client.stream("GET", path + f"/stream?after_sequence={cursor}", headers=headers) as second:
        events = list(frames(second, run))
    require(events)
    last = events[-1]
    require(last["type"] == "run.completed" and last["payload"]["status"] == "SUCCEEDED")
    # Deltas are not persisted. Compare to the ordered structural events rather
    # than requiring contiguous sequence numbers or accepting a missing frame.
    history = [event, *events]
    for frame in history:
        if "event_keys" in row or "agent_version_id" in frame:
            require(frame["agent_version_id"] == body["agent_version_id"])
    if "event_keys" in row:
        require([[e["sequence"], e["type"], e["event_id"]] for e in history] == row["event_keys"])
        require(gate._count(last["payload"], "model_step_count") == 1)
        require(gate._count(last["payload"], "tool_call_count") == 0)
    require(
        not any(
            e["type"] in {"run.started", "run.completed", "run.failed", "run.cancelled"}
            for e in events[:-1]
        )
    )
    return denial, dict(
        run_id=run,
        conversation_id=conv,
        returned_run_id=last["run_id"],
        status=second.status_code,
        disconnected=first.is_closed,
        last_sequence=cursor,
        after_sequence=cursor,
        sequences=[e["sequence"] for e in events],
        terminal_sequence=last["sequence"],
        final_matches=last["payload"]["output"] == body["final_output"],
    )


def verify(data, rows, client, *, require_snapshot=False):
    """Check the full SQL snapshot on host. Legacy offline fixtures omit its columns."""
    _validate(data)
    if require_snapshot or any("peer_bound" in r or "event_keys" in r for r in rows):
        require({"final_matches", "extra_assistant_messages"} <= data["replay"].keys())
        _check_snapshot(rows)
    require(len(rows) == 3 and [r["sequence"] for r in rows] == [1, 2, 3])
    require(len({str(r["agent_version_id"]) for r in rows}) == 1)
    turns = []
    for site, row in zip(data["site"], rows, strict=True):
        evidence = platform(row)
        require(gate._turn_key(site) == gate._turn_key(evidence))
        turns.append({"site": site, "platform": evidence})
    replay = data["replay"]
    row = next(r for r in rows if r["client_token"] == replay["client_token"])
    denial, resume = probe(client, data, row)
    return gate.evaluate(
        {
            "schema_version": 2,
            "source": "observed",
            "turns": turns,
            "replay": dict(replay, extra_runs=row["runs"] - 3, extra_model_calls=row["calls"] - 3),
            "denial": denial,
            "resume": resume,
        }
    )


def main():
    reason = "invalid_input"
    try:
        require(len(sys.argv) == 1)
        data = parse(sys.stdin.buffer.read(65537))
        reason = "database_evidence"
        rows = read_rows(data)
        token = os.environ["AGENTHUB_COACH_TOKEN"]
        require(len(token) >= 32)
        reason = "receipt_verification"
        with httpx.Client(
            base_url=_ROOT,
            trust_env=False,
            follow_redirects=False,
            timeout=10,
            headers={"Authorization": f"Bearer {token}"},
        ) as client:
            report = verify(data, rows, client, require_snapshot=True)
    except Exception:
        print(json.dumps({"passed": False, "errors": {reason: 1}}))
        return 2 if reason == "invalid_input" else 1
    print(json.dumps(report, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
