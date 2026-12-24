"""One synthetic IF turn, one read-only AH snapshot. No HTTP or media access."""

import json
import os
import re
import sys
import unicodedata
from decimal import Decimal
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import DateTime, create_engine, make_url, text

from packages.voice.contracts import MAX_INPUT_BYTES, MAX_OUTPUT_BYTES, Usage
from packages.voice.profile import estimate

_REQUIRED = {
    "synthetic",
    "workspace_id",
    "actor_id",
    "agent_version_id",
    "subject_id",
    "conversation_id",
}
_CONTROLS = {"other_subject_id", "other_conversation_id"}
_SELECTORS = {"run_id", "voice_request_id", "voice_singleton"}


def _require(ok):
    if not ok:
        raise ValueError("unverified")


def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def parse(raw: bytes) -> dict:
    _require(len(raw) <= 4096)
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    _require(type(data) is dict and data.get("synthetic") is True)
    _require(_REQUIRED <= data.keys() <= _REQUIRED | _CONTROLS | _SELECTORS)
    _require(len(data.keys() & _SELECTORS) == 1)
    params = {}
    for key, value in data.items():
        if key == "voice_request_id":
            _require(re.fullmatch("[0-9a-f]{32}", value))
            params["request_hash"] = sha256(value.encode("ascii")).hexdigest()
        elif key == "voice_singleton":
            _require(value is True)
        elif key != "synthetic":
            _require(type(value) is str)
            uid = UUID(value)
            _require(uid.int and str(uid) == value)
            params[key] = uid
    for key in _CONTROLS & data.keys():
        _require(params[key] != params[key.removeprefix("other_")])
    return params


def _pin(params, env):
    for key, name in (
        ("workspace_id", "WORKSPACE"),
        ("actor_id", "ACTOR"),
        ("agent_version_id", "VERSION"),
    ):
        _require(params[key] == UUID(env[f"AGENTHUB_COACH_{name}_ID"]))
    params["agent_id"] = UUID(env["AGENTHUB_COACH_AGENT_ID"])
    _require(params["agent_id"].int)
    params["spec"] = env["AGENTHUB_COACH_SPEC_HASH"]
    _require(re.fullmatch("[0-9a-f]{64}", params["spec"]))
    if "run_id" not in params:
        params["profile"] = env["AGENTHUB_VOICE_PROFILE_HASH"]
        _require(re.fullmatch("[0-9a-f]{64}", params["profile"]))


# All substitutions below are closed SQL fragments. Only bound values come from stdin.
_BINDING = """
FROM coach_bindings b
JOIN agent_threads h ON h.workspace_id=b.workspace_id AND h.id=b.thread_id
 AND h.agent_id=b.agent_id AND h.created_by=b.actor_id
JOIN agent_versions a ON a.workspace_id=b.workspace_id AND a.agent_id=b.agent_id
 AND a.id=:agent_version_id AND a.resolved_spec_hash=:spec
"""
_OWNER = """
WHERE b.workspace_id=:workspace_id AND b.actor_id=:actor_id AND b.agent_id=:agent_id
 AND b.subject_id=:subject_id
"""
_COACH = (
    _BINDING
    + """
JOIN agent_runs r ON r.workspace_id=b.workspace_id AND r.thread_id=h.id
 AND r.created_by=b.actor_id AND r.agent_version_id=a.id AND r.resolved_spec_hash=:spec
JOIN thread_turns t ON t.workspace_id=b.workspace_id AND t.thread_id=h.id
 AND t.agent_run_id=r.id AND t.id=r.thread_turn_id AND t.agent_version_id=a.id
 AND t.user_input=r.input_text AND NOT t.legacy_recovery_required
JOIN coach_requests q ON q.workspace_id=b.workspace_id AND q.thread_id=h.id
 AND q.client_token=t.client_token
"""
    + _OWNER
    + """
 AND b.conversation_id=:conversation_id AND b.revoked_at IS NULL
 AND r.id=:run_id AND NOT r.is_evaluation
 AND NOT EXISTS (SELECT 1 FROM thread_turns x WHERE x.workspace_id=b.workspace_id
                 AND x.agent_run_id=r.id AND x.id<>t.id)
"""
)

# Fix the original target before substituting either negative control. The singleton
# count includes failed, reserved, differently versioned and otherwise ineligible rows.
_VOICE = (
    _BINDING
    + """
JOIN voice_turns v ON v.workspace_id=b.workspace_id AND v.thread_id=h.id
 AND v.subject_id=b.subject_id AND v.conversation_id=b.conversation_id
 AND v.agent_version_id=a.id AND v.profile_hash=:profile
"""
    + _OWNER
    + """
 AND b.conversation_id=:conversation_id
 AND (b.revoked_at IS NULL OR b.revoked_at>=v.finished_at)
 AND v.id IN (SELECT x.id FROM voice_turns x WHERE x.workspace_id=:workspace_id
              AND x.subject_id=:original_subject AND x.conversation_id=:original_conversation)
"""
)
_SINGLE = """
 AND (SELECT count(*) FROM voice_turns x WHERE x.workspace_id=:workspace_id
      AND x.subject_id=:original_subject AND x.conversation_id=:original_conversation)=1
"""


def _negative_checks(db, scope, params):
    for control in sorted(_CONTROLS):
        key = control.removeprefix("other_")
        other = {**params, key: params.get(control, uuid4())}
        if control in params:
            check = "SELECT 1 " + _BINDING + _OWNER + " AND b.revoked_at IS NULL"
            if key == "conversation_id":
                check += " AND b.conversation_id=:conversation_id"
            _require(db.scalar(text(check + " LIMIT 1"), other) == 1)
        _require(db.scalar(text("SELECT 1 " + scope + " LIMIT 1"), other) is None)


def _projection(column, keys):
    # Preserve JSON types (including bool vs int), never fetch an entire JSON document.
    return ", ".join(f"CAST({column}->'{key}' AS text) AS {key}" for key in keys)


def _values(row, keys):
    return {k: json.loads(row[k]) if row[k] is not None else None for k in keys}


def _count(n):
    _require(type(n) is int and 0 <= n < 2**63)
    return n


def _ms(n):
    _require(type(n) in (float, int) and 0 <= n < 1e12)
    return n


def _elapsed(start, end):
    return _ms(round((end - start).total_seconds() * 1000, 3))


_TOKENS = ("input_tokens", "output_tokens", "total_tokens", "cached_tokens")
_RUN = (
    """
SELECT encode(sha256(convert_to(CAST(r.id AS text), 'UTF8')), 'hex') AS execution_id,
 encode(sha256(convert_to(r.input_text, 'UTF8')), 'hex') AS input_sha256,
 encode(sha256(convert_to(r.final_output, 'UTF8')), 'hex') AS final_output_sha256,
 r.started_at, r.completed_at, r.total_input_tokens, r.total_output_tokens,
 r.total_tokens, r.total_cached_tokens, r.total_cost_amount, r.cost_currency
"""
    + _COACH
    + """
 AND r.status='SUCCEEDED' AND r.completed_at IS NOT NULL AND r.failure_code IS NULL
 AND r.event_log_complete AND NOT r.event_log_failed AND r.model_step_count=1
 AND r.tool_call_count=0 AND r.total_tokens=r.total_input_tokens+r.total_output_tokens
 AND length(translate(r.final_output, :invisible, ''))>0
 AND NOT EXISTS (SELECT 1 FROM run_steps x WHERE x.workspace_id=r.workspace_id
    AND x.agent_run_id=r.id
    AND x.kind IN ('AUXILIARY_MODEL','TOOL_PROPOSAL','TOOL_EXECUTE','ACTION'))
"""
)
_STEP = (
    """
SELECT """
    + _projection("s.safe_metadata", _TOKENS)
    + """,
 s.safe_metadata->>'provider' AS provider, s.safe_metadata->>'model' AS model,
 CASE WHEN s.safe_metadata->>'presentation_v1' IS NULL
        AND CAST(s.coach_view->'v' AS text)='1'
        AND jsonb_typeof(s.coach_view->'blocks')='array'
      THEN jsonb_array_length(s.coach_view->'blocks') BETWEEN 1 AND 4
      ELSE false END AS interactive_view_present,
 s.safe_metadata->>'provider'=a.resolved_spec->'model'->>'provider'
 AND s.safe_metadata->>'model'=a.resolved_spec->'model'->>'model'
 AND s.safe_metadata->>'usage_source'='generation' AND s.status='SUCCEEDED'
 AND CAST(s.safe_metadata->'model_round' AS text)='1'
 AND CAST(s.safe_metadata->'tool_count' AS text)='0' AS valid
FROM run_steps s JOIN agent_versions a ON a.workspace_id=s.workspace_id AND a.id=:agent_version_id
WHERE s.workspace_id=:workspace_id AND s.agent_run_id=:run_id AND s.kind='MODEL'
"""
)
_EVENTS = (
    """
SELECT e.sequence, e.event_type, e.occurred_at, e.payload->>'status' AS status,
 count(*) OVER (PARTITION BY e.event_id) AS occurrences, length(trim(e.event_id)) AS id_size,
 CAST(e.payload->'model_round' AS text) AS model_round,
 (jsonb_typeof(e.payload->'output')='string' AND e.payload->>'output'=r.final_output
  AND CAST(e.payload->'model_step_count' AS text)='1'
  AND CAST(e.payload->'tool_call_count' AS text)='0') AS final_match,
 """
    + _projection("e.payload", _TOKENS)
    + """
FROM agent_run_events e JOIN agent_runs r ON r.workspace_id=e.workspace_id AND r.id=e.agent_run_id
WHERE e.workspace_id=:workspace_id AND e.agent_run_id=:run_id ORDER BY e.sequence LIMIT 65
"""
)


def _stream(events, tokens):
    _require(4 <= len(events) <= 64)
    previous = 0
    lifecycle = []
    usage_seen = False
    for event in events:
        _require(event.occurrences == 1 and event.id_size and event.sequence > previous)
        previous = event.sequence  # message.delta is not persisted
        if event.event_type == "usage":
            usage = _values(event, _TOKENS)
            _require(not usage_seen and len(lifecycle) == 2 and usage == tokens)
            _require(all(type(usage[k]) is type(tokens[k]) for k in _TOKENS))
            usage_seen = True
        elif event.event_type == "context.budget":
            _require(len(lifecycle) in (1, 2))
        else:
            lifecycle.append(event)
    _require(
        [e.event_type for e in lifecycle]
        == ["run.started", "message.started", "message.completed", "run.completed"]
    )
    first, start, end, last = lifecycle
    _require(first.status == "RUNNING" and end.status == last.status == "SUCCEEDED")
    _require(start.model_round == end.model_round == "1" and last.final_match)
    _require(first.occurred_at <= start.occurred_at <= end.occurred_at <= last.occurred_at)
    return _elapsed(start.occurred_at, end.occurred_at)


def _coach(db, params):
    timestamp = DateTime(timezone=True)
    query = text(_RUN).columns(started_at=timestamp, completed_at=timestamp)
    # Reject blank/control-only completions without fetching any answer text.
    invisible = "".join(
        chr(i)
        for i in range(1, 65536)
        if unicodedata.category(chr(i)) in {"Cc", "Cf", "Zs", "Zl", "Zp"}
    )
    run = db.execute(query, dict(params, invisible=invisible)).mappings().one()
    step = db.execute(text(_STEP), params).mappings().one()
    _require(step.valid)
    for name in (step.provider, step.model):
        _require(
            name.strip()
            and not re.search(r"mock|stub|fake|replay|synthetic|dummy|\btest\b", name, re.I)
        )
    tokens = _values(step, _TOKENS)
    _require(_count(tokens["input_tokens"]) and _count(tokens["output_tokens"]))
    _require(_count(tokens["total_tokens"]) == run.total_tokens)
    _require(
        tokens["input_tokens"] == run.total_input_tokens
        and tokens["output_tokens"] == run.total_output_tokens
    )
    cached = tokens["cached_tokens"]
    _require(
        cached == run.total_cached_tokens
        and (cached is None or _count(cached) <= run.total_input_tokens)
    )
    query = text(_EVENTS).columns(occurred_at=timestamp)
    events = db.execute(query, params).mappings().all()
    result = dict(
        tokens,
        model_steps=1,
        model_ms=_stream(events, tokens),
        elapsed_ms=_elapsed(run.started_at, run.completed_at),
        sse_events=len(events),
    )
    if run.total_cost_amount is not None:
        _require(run.cost_currency in {"CNY", "USD"} and run.total_cost_amount >= 0)
        result.update(
            estimated_cost=format(Decimal(str(run.total_cost_amount)), "f"),
            currency=run.cost_currency,
        )
    return {
        "execution_id": run.execution_id,
        "input_sha256": run.input_sha256,
        "final_output_sha256": run.final_output_sha256,
        "interactive_view_present": bool(step.interactive_view_present),
        "metrics": result,
    }


_VOICE_TIMES = ("elapsed_ms", "asr_final_ms", "server_audio_ms", "tts_first_audio_ms")
_VOICE_KEYS = (
    *_VOICE_TIMES,
    "first_sound_ms",
    "input_bytes",
    "output_bytes",
    "usage_complete",
    "script_matched",
    "tts_started",
    "tts_finished",
    "asr_seconds",
    "tts_characters",
    "reasoning_tokens",
    *(
        role + suffix
        for role in ("expert", "foreground", "classifier")
        for suffix in ("_called", "_in", "_out")
    ),
    "expert_first_token_ms",
    "foreground_first_token_ms",
)


def _voice(db, scope, params):
    statement = (
        """SELECT encode(sha256(convert_to(CAST(v.id AS text), 'UTF8')), 'hex') AS execution_id,
           v.estimated_cny, """
        + _projection("v.metrics", _VOICE_KEYS)
        + scope
        + """
 AND v.status='SUCCEEDED' AND v.finished_at>=v.created_at AND v.finished_at<v.expires_at
 AND v.metrics->'failure_code' IS NULL AND v.estimated_cny=v.charged_cny
"""
    )
    row = db.execute(text(statement), params).mappings().one()
    m = _values(row, _VOICE_KEYS)
    _require(m["usage_complete"] is True and m["script_matched"] is True)
    for key, limit in (("input_bytes", MAX_INPUT_BYTES), ("output_bytes", MAX_OUTPUT_BYTES)):
        _require(0 < _count(m[key]) <= limit and m[key] % 2 == 0)
    _require(0 < _count(m["tts_started"]) == _count(m["tts_finished"]))
    metrics = {key: _ms(m[key]) for key in _VOICE_TIMES}
    _require(max(metrics.values()) == metrics["elapsed_ms"])
    if m["first_sound_ms"] is not None:
        _require(_count(m["first_sound_ms"]) <= 120000)
        metrics["first_sound_ms"] = m["first_sound_ms"]
    usage = {"asr_seconds": _count(m["asr_seconds"]), "tts_characters": _count(m["tts_characters"])}
    metrics.update(usage)
    called = {}
    for role in ("classifier", "expert", "foreground"):
        flag = m[role + "_called"]
        _require(type(flag) is bool)
        called[role] = flag
        for suffix in ("_in", "_out"):
            key = role + suffix
            usage[key] = _count(m[key])
            _require(bool(usage[key]) == flag)
            if flag:
                metrics[key] = usage[key]
        if role != "classifier" and flag:
            name = role + "_first_token_ms"
            metrics[name] = _ms(m[name])
            _require(metrics["asr_final_ms"] <= metrics[name] <= metrics["elapsed_ms"])
    if m["reasoning_tokens"] is not None:
        _require(_count(m["reasoning_tokens"]) <= usage["expert_out"])
    amount = estimate(Usage(**usage), **called)
    _require(amount is not None and amount == Decimal(str(row.estimated_cny)))
    metrics.update(
        estimated_cny=format(amount, "f"), model_generated=called["expert"] or called["foreground"]
    )
    return {"execution_id": row.execution_id, "metrics": metrics}


def _snapshot(db, params):
    coach = "run_id" in params
    if coach:
        scope = _COACH
        evidence = _coach(db, params)
        match = "run"
    else:
        params = dict(
            params,
            original_subject=params["subject_id"],
            original_conversation=params["conversation_id"],
        )
        by_key = "request_hash" in params
        scope = _VOICE + (" AND v.request_key_hash=:request_hash" if by_key else _SINGLE)
        evidence = _voice(db, scope, params)
        match = "request_hash" if by_key else "singleton"
    _negative_checks(db, scope, params)
    return dict(
        passed=True,
        kind="coach" if coach else "voice",
        match=match,
        status="SUCCEEDED",
        identity_match=True,
        terminal=True,
        other_subject_denied=True,
        other_conversation_denied=True,
        bound_subject_control="other_subject_id" in params,
        bound_conversation_control="other_conversation_id" in params,
        **evidence,
    )


def prove(raw: bytes, env) -> tuple[int, dict]:
    try:
        params = parse(raw)
    except Exception:
        return 2, {"passed": False, "error": "invalid_input"}
    try:
        _pin(params, env)
        url = make_url(env["AGENTHUB_DATABASE_URL"])
        _require(url.get_backend_name() == "postgresql")
        engine = create_engine(
            url.set(drivername="postgresql+psycopg"),
            hide_parameters=True,
            connect_args={"connect_timeout": 5},
        )
        try:
            with engine.connect() as db:
                db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                db.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
                db.scalar(
                    text("SELECT set_config('app.workspace_id', :ws, true)"),
                    {"ws": str(params["workspace_id"])},
                )
                report = _snapshot(db, params)
        finally:
            engine.dispose()
        return 0, report
    except Exception:
        # No SQL, exception text, credential, identifier or free-form model field.
        return 1, {"passed": False, "error": "unverified"}


if __name__ == "__main__":
    code, result = prove(sys.stdin.buffer.read(4097) if len(sys.argv) == 1 else b"", os.environ)
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    sys.exit(code)
