"""python -m scripts.coach_receipts < receipts.json (on the AH host only).

Use a dedicated synthetic thread with exactly three finished single-generation
turns. After a real IF retry supply UTF-8 JSON with these four fields:
  site: three v2 site objects, in order, with actual IDs, not aliases.
    Each contains the first seven replay fields below plus backend="agenthub",
    settlements=1, quota_debits=1 and assistant_messages=1.
  replay: subject, conversation_id, thread_id, turn_id, run_id, client_token,
    request_id, same_input=true, status=200, extra_quota_debits=0, extra_settlements=0.
    Optional v2 extra_runs=0 and extra_model_calls=0 are recomputed from AH.
  other_subject: another synthetic user's UUID.
  other_conversation_id: a second active conversation owned by the first user.
Use the service environment (AGENTHUB_DATABASE_URL and AGENTHUB_COACH_{TOKEN,
WORKSPACE_ID,ACTOR_ID,AGENT_ID}). Only aggregate results go to stdout.

Counts measure persisted excess over one Run and MODEL per original turn.
They cannot prove billing, unrecorded provider attempts or the IF retry itself.
Disconnect probes exercise historical SSE, never an in-flight generation.
"""

import json
import os
import re
import sys
from uuid import UUID, uuid4

import httpx
from sqlalchemy import create_engine, make_url, text

from scripts import coach_evaluation as gate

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
    require(set(data) == {"site", "replay", "other_subject", "other_conversation_id"})
    rows, replay = data["site"], data["replay"]
    require(isinstance(rows, list) and len(rows) == 3)
    require(set(replay) in (_REPLAY, _REPLAY | {"extra_runs", "extra_model_calls"}))
    require(all(gate._count(replay, k) == 0 for k in set(replay) - _REPLAY))
    keys = [gate._turn_key(row) for row in rows]
    require(len({k[:3] for k in keys}) == 1)
    require(all(len({k[i] for k in keys}) == 3 for i in (3, 4, 5)))
    require(gate._uuid(data, "other_subject") != keys[0][0])
    require(gate._uuid(data, "other_conversation_id") != keys[0][1])
    for row in rows:
        require(set(row) == _SITE and row["backend"] == "agenthub")
        require(isinstance(row["request_id"], str) and 0 < len(row["request_id"].strip()) <= 128)
        require(all(gate._count(row, k) == 1 for k in _SITE - _KEY - {"backend"}))
    require(len({row["request_id"] for row in rows}) == 3)
    require(any(all(row[k] == replay[k] for k in _KEY) for row in rows))
    require(replay["same_input"] is True and gate._count(replay, "status") == 200)
    require(all(gate._count(replay, k) == 0 for k in ("extra_quota_debits", "extra_settlements")))
    return data


# Count the whole thread independently of the join. A missing reverse pointer
# or extra failed Run must not disappear behind the successful rows.
_ROWS = text("""
SELECT b.subject_id AS subject, b.conversation_id, b.thread_id, t.id AS turn_id,
       t.client_token, t.sequence, r.id AS run_id, r.agent_version_id, r.status,
       r.final_output, r.model_step_count, r.total_input_tokens, r.total_output_tokens,
       s.status AS step_status, s.kind, s.safe_metadata,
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
 AND r.completed_at IS NOT NULL AND r.tool_call_count=0
 AND EXISTS (
   SELECT 1 FROM jsonb_array_elements(
     jsonb_build_array(v.resolved_spec->'model') ||
     coalesce(v.resolved_spec->'model'->'fallback_profiles', '[]'::jsonb)
   ) AS route(profile)
   WHERE route.profile->>'provider'=s.safe_metadata->>'provider'
     AND route.profile->>'model'=s.safe_metadata->>'model')
 AND EXISTS (SELECT 1 FROM coach_bindings alt WHERE alt.workspace_id=b.workspace_id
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


def platform(row):
    meta = row["safe_metadata"]
    require(row["runs"] == row["turns"] == row["calls"] == 3 and row["model_step_count"] == 1)
    require(row["kind"] == "MODEL" and row["step_status"] == row["status"] == "SUCCEEDED")
    require(meta["usage_source"] == "generation" and row["final_output"].strip())
    for field in ("provider", "model"):
        name = meta[field].strip().lower()
        require(name and not re.search(r"mock|stub|fake|replay|synthetic|dummy|\btest\b", name))
    usage = {k: gate._count(meta, k) for k in ("input_tokens", "output_tokens")}
    require(all(value and value == row["total_" + k] for k, value in usage.items()))
    return {
        **{k: str(row[k]) for k in _KEY - {"request_id"}},
        "agent_version_id": str(row["agent_version_id"]),
        "status": row["status"],
        "provider_mode": "live",
        "model_steps": row["model_step_count"],
        **usage,
    }


def frames(response, run):
    require(response.status_code == 200)
    require(response.headers["content-type"].split(";")[0] == "text/event-stream")
    name = payload = None
    for line in response.iter_lines():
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
        rid = str(uuid4())
        response = client.get(
            f"{conversation}/runs/{run}", headers={"X-Coach-Subject": subject, "X-Request-ID": rid}
        )
        require(
            response.status_code == 404
            and decode(response.content)
            == {"error": {"code": code, "message": message, "request_id": rid}}
        )
        denial[field] = response.status_code
    denial["disclosed"] = False
    with client.stream("GET", path + "/stream?after_sequence=0", headers=headers) as first:
        event = next(frames(first, run))
        require(event["type"] not in {"run.completed", "run.failed", "run.cancelled"})
        cursor = event["sequence"]
    with client.stream("GET", path + f"/stream?after_sequence={cursor}", headers=headers) as second:
        events = list(frames(second, run))
    last = events[-1]
    require(last["type"] == "run.completed" and last["payload"]["status"] == "SUCCEEDED")
    require(
        not any(e["type"] in {"run.completed", "run.failed", "run.cancelled"} for e in events[:-1])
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


def verify(data, rows, client):
    require(len(rows) == 3 and [r["sequence"] for r in rows] == [1, 2, 3])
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
            report = verify(data, rows, client)
    except Exception:
        print(json.dumps({"passed": False, "errors": {reason: 1}}))
        return 2 if reason == "invalid_input" else 1
    print(json.dumps(report, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
