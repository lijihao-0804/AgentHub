"""Synthetic, in-memory only. Never load a real service configuration."""

import json
from hashlib import sha256
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import NoResultFound

from scripts import interviewforge_v3_proof as proof


def uid():
    return str(uuid4())


def digest(value):
    return sha256(value.encode("utf-8")).hexdigest()


WS, ACTOR, AGENT, VERSION, SUBJECT, CONV, THREAD, RUN, TURN, VOICE = (uid() for _ in range(10))
PEER, OTHER = uid(), uid()
KEY = uuid4().hex
INPUT = " private\t\r\n字🙂e\u0301 "
ANSWER = "  α\r\n表🙂e\u0301 \n"
PINS = {
    "AGENTHUB_COACH_WORKSPACE_ID": WS,
    "AGENTHUB_COACH_ACTOR_ID": ACTOR,
    "AGENTHUB_COACH_AGENT_ID": AGENT,
    "AGENTHUB_COACH_VERSION_ID": VERSION,
    "AGENTHUB_COACH_SPEC_HASH": "3" * 64,
    "AGENTHUB_VOICE_PROFILE_HASH": "4" * 64,
}
BASE = dict(
    synthetic=True,
    workspace_id=WS,
    actor_id=ACTOR,
    agent_version_id=VERSION,
    subject_id=SUBJECT,
    conversation_id=CONV,
)
TEXT = {"run_id": RUN}
SINGLE = {"voice_singleton": True}
BY_KEY = {"voice_request_id": KEY}
CONTROLS = dict(other_subject_id=PEER, other_conversation_id=OTHER)


def raw(fields):
    return json.dumps(BASE | fields).encode()


def at(s):
    return f"2026-01-01 00:00:{s:02d}"


@pytest.fixture
def db():
    engine = create_engine("sqlite://", hide_parameters=True)

    @event.listens_for(engine, "before_cursor_execute", retval=True)
    def adapt_uuids(conn, cursor, statement, parameters, context, many):
        return statement, tuple(str(v) if isinstance(v, UUID) else v for v in parameters)

    with engine.connect() as conn:
        # Preserve projection and join SQL. Stand in for PostgreSQL scalar functions.
        sql = conn.connection.driver_connection
        sql.create_function("convert_to", 2, lambda value, encoding: value.encode(encoding))
        sql.create_function("sha256", 1, lambda value: sha256(value).digest())
        sql.create_function("encode", 2, lambda value, fmt: value.hex() if fmt == "hex" else None)
        sql.create_function(
            "translate", 3, lambda s, chars, _: s.translate(dict.fromkeys(map(ord, chars)))
        )
        sql.create_function(
            "jsonb_typeof", 1, lambda s: {'"': "string", "[": "array"}.get(s[0]) if s else None
        )
        sql.create_function("jsonb_array_length", 1, lambda s: len(json.loads(s)))
        tables = set()

        def row(table, **data):
            data["workspace_id"] = WS
            select = ", ".join(f":{k} AS {k}" for k in data)
            prefix = f"INSERT INTO {table}" if table in tables else f"CREATE TABLE {table} AS"
            tables.add(table)
            conn.execute(text(f"{prefix} SELECT {select}"), data)

        for subject, conv, thread in (
            (SUBJECT, CONV, THREAD),
            (SUBJECT, OTHER, uid()),
            (PEER, uid(), uid()),
        ):
            row(
                "coach_bindings",
                subject_id=subject,
                conversation_id=conv,
                actor_id=ACTOR,
                agent_id=AGENT,
                thread_id=thread,
                revoked_at=None,
            )
            row("agent_threads", id=thread, agent_id=AGENT, created_by=ACTOR)
        model = {"provider": "vendor", "model": "model-private"}
        row(
            "agent_versions",
            id=VERSION,
            agent_id=AGENT,
            resolved_spec_hash="3" * 64,
            resolved_spec=json.dumps({"model": model}),
        )
        row("coach_requests", thread_id=THREAD, client_token="1" * 32)
        row(
            "thread_turns",
            id=TURN,
            thread_id=THREAD,
            agent_run_id=RUN,
            agent_version_id=VERSION,
            user_input=INPUT,
            client_token="1" * 32,
            legacy_recovery_required=False,
        )
        row(
            "agent_runs",
            id=RUN,
            thread_id=THREAD,
            thread_turn_id=TURN,
            created_by=ACTOR,
            agent_version_id=VERSION,
            resolved_spec_hash="3" * 64,
            status="SUCCEEDED",
            failure_code=None,
            event_log_complete=True,
            event_log_failed=False,
            is_evaluation=False,
            input_text=INPUT,
            final_output=ANSWER,
            model_step_count=1,
            tool_call_count=0,
            started_at=at(0),
            completed_at=at(5),
            total_input_tokens=12,
            total_output_tokens=8,
            total_tokens=20,
            total_cached_tokens=2,
            total_cost_amount=0.001,
            cost_currency="CNY",
        )
        tokens = dict(input_tokens=12, output_tokens=8, total_tokens=20, cached_tokens=2)
        meta = dict(**tokens, **model, usage_source="generation", model_round=1, tool_count=0)
        row(
            "run_steps",
            agent_run_id=RUN,
            kind="MODEL",
            status="SUCCEEDED",
            safe_metadata=json.dumps(meta),
            coach_view=None,
        )
        for i, (name, payload) in enumerate(
            [
                ("run.started", {"status": "RUNNING"}),
                ("context.budget", {"model_round": 1}),
                ("message.started", {"model_round": 1}),
                ("usage", tokens),
                ("message.completed", {"model_round": 1, "status": "SUCCEEDED"}),
                (
                    "run.completed",
                    dict(status="SUCCEEDED", output=ANSWER, model_step_count=1, tool_call_count=0),
                ),
            ]
        ):
            row(
                "agent_run_events",
                agent_run_id=RUN,
                sequence=i * 2 + 1,
                event_id=uid(),
                event_type=name,
                occurred_at=at(i),
                payload=json.dumps(payload),
            )
        metrics = dict(
            expert_called=True,
            expert_in=100,
            expert_out=50,
            expert_first_token_ms=415,
            foreground_called=False,
            foreground_in=0,
            foreground_out=0,
            classifier_called=False,
            classifier_in=0,
            classifier_out=0,
            asr_seconds=2,
            tts_characters=10,
            tts_started=1,
            tts_finished=1,
            input_bytes=10240,
            output_bytes=20480,
            usage_complete=True,
            script_matched=True,
            elapsed_ms=3000,
            asr_final_ms=200,
            server_audio_ms=850,
            tts_first_audio_ms=843.3,
            first_sound_ms=922,
            extra="private",
        )
        row(
            "voice_turns",
            id=VOICE,
            thread_id=THREAD,
            subject_id=SUBJECT,
            conversation_id=CONV,
            agent_version_id=VERSION,
            profile_hash="4" * 64,
            request_key_hash=digest(KEY),
            status="SUCCEEDED",
            created_at=at(1),
            finished_at=at(4),
            expires_at=at(6),
            charged_cny="0.0022600000",
            estimated_cny="0.0022600000",
            metrics=json.dumps(metrics),
        )
        yield conn
    engine.dispose()


def check(db, **fields):
    params = proof.parse(raw(fields))
    proof._pin(params, PINS)
    db.exec_driver_sql("PRAGMA query_only=ON")
    try:
        return proof._snapshot(db, params)
    finally:
        db.exec_driver_sql("PRAGMA query_only=OFF")


@pytest.mark.parametrize("fields", [TEXT, BY_KEY, SINGLE])
def test_minimal_scoped_receipt(db, fields):
    report = check(db, **fields, **CONTROLS)
    assert report["passed"] and report["terminal"] and report["identity_match"]
    assert report["other_subject_denied"] and report["other_conversation_denied"]
    assert report["bound_subject_control"] and report["bound_conversation_control"]
    assert report["execution_id"] == digest(RUN if fields == TEXT else VOICE)
    assert report["status"] == "SUCCEEDED"
    output = json.dumps(report, ensure_ascii=False)
    for marker in (
        ACTOR,
        WS,
        AGENT,
        VERSION,
        SUBJECT,
        CONV,
        THREAD,
        RUN,
        TURN,
        VOICE,
        PEER,
        OTHER,
        "private",
        "表",
        KEY,
        digest(KEY),
    ):
        assert marker not in output
    m = report["metrics"]
    if fields == TEXT:
        assert report["input_sha256"] == digest(INPUT)
        assert report["final_output_sha256"] == digest(ANSWER)
        assert report["interactive_view_present"] is False
        assert (m["elapsed_ms"], m["model_ms"], m["sse_events"]) == (5000, 2000, 6)
        assert (m["input_tokens"], m["output_tokens"], m["cached_tokens"]) == (12, 8, 2)
    else:
        assert {"input_sha256", "final_output_sha256", "interactive_view_present"}.isdisjoint(
            report
        )
        assert m["model_generated"]
        assert (m["first_sound_ms"], m["expert_first_token_ms"]) == (922, 415)
        assert m["estimated_cny"] == "0.00226"


def test_released_voice_and_missing_playback(db):
    db.execute(
        text("UPDATE coach_bindings SET revoked_at=:t WHERE conversation_id=:c"),
        {"t": at(5), "c": CONV},
    )
    db.exec_driver_sql("UPDATE voice_turns SET metrics=json_remove(metrics,'$.first_sound_ms')")
    report = check(db, **SINGLE)
    assert "first_sound_ms" not in report["metrics"]
    assert report["match"] == "singleton" and not report["bound_subject_control"]
    assert check(db, **BY_KEY)["execution_id"] == report["execution_id"]
    with pytest.raises(NoResultFound):
        check(db, **TEXT)
    db.execute(text("UPDATE coach_bindings SET revoked_at=:t"), {"t": at(2)})
    with pytest.raises(NoResultFound):
        check(db, **SINGLE)


@pytest.mark.parametrize(
    "version,blocks,present",
    [
        (
            1,
            [{"type": "sequence", "title": "private-card", "items": ["A", "B"], "active": 1}],
            True,
        ),
        (2, [{}], False),
        (1, [], False),
        (1, [{}] * 5, False),
        (1, {}, False),
    ],
)
def test_ah_card_presence_only(db, version, blocks, present):
    db.execute(
        text("UPDATE run_steps SET coach_view=:v"),
        {"v": json.dumps({"v": version, "blocks": blocks})},
    )
    report = check(db, **TEXT)
    assert report["interactive_view_present"] is present
    assert "private-card" not in json.dumps(report)
    db.exec_driver_sql(
        "UPDATE run_steps SET safe_metadata=json_set(safe_metadata,'$.presentation_v1','legacy')"
    )
    assert check(db, **TEXT)["interactive_view_present"] is False


def test_input_binding_detects_substitution_even_with_same_final(db):
    first = check(db, **TEXT)
    replacement = INPUT.replace("\r\n", "\n")
    db.execute(text("UPDATE agent_runs SET input_text=:value"), {"value": replacement})
    db.execute(text("UPDATE thread_turns SET user_input=:value"), {"value": replacement})
    second = check(db, **TEXT)
    assert second["input_sha256"] == digest(replacement) != first["input_sha256"]
    assert second["final_output_sha256"] == first["final_output_sha256"]


@pytest.mark.parametrize(
    "status", ["FAILED", "RESERVED", "UNKNOWN_OUTCOME", "CANCELLED", "SUCCEEDED"]
)
def test_singleton_must_be_unique_before_success_or_version_filter(db, status):
    db.exec_driver_sql("INSERT INTO voice_turns SELECT * FROM voice_turns")
    db.execute(
        text(
            "UPDATE voice_turns SET id=:i, request_key_hash=:k, status=:s,"
            " agent_version_id=:v WHERE rowid=2"
        ),
        dict(i=uid(), k=digest(uid()), s=status, v=uid()),
    )
    with pytest.raises(NoResultFound):
        check(db, **SINGLE)
    assert check(db, **BY_KEY)["match"] == "request_hash"
    with pytest.raises(NoResultFound):
        check(db, voice_request_id=uuid4().hex)


@pytest.mark.parametrize("fields", [TEXT, SINGLE, BY_KEY])
@pytest.mark.parametrize(
    "key",
    [
        "actor_id",
        "workspace_id",
        "agent_version_id",
        "subject_id",
        "conversation_id",
        "other_subject_id",
        "other_conversation_id",
    ],
)
def test_wrong_identity_or_inactive_control(db, fields, key):
    with pytest.raises((ValueError, NoResultFound)):
        check(db, **fields, **{key: uid()})


@pytest.mark.parametrize(
    "mutation",
    [
        "DELETE FROM coach_requests",
        "UPDATE agent_runs SET created_by='wrong'",
        "UPDATE agent_runs SET event_log_complete=0",
        "UPDATE agent_runs SET is_evaluation=1",
        "UPDATE agent_runs SET total_tokens=19",
        "UPDATE agent_runs SET final_output='different'",
        "UPDATE thread_turns SET user_input='different'",
        "UPDATE thread_turns SET legacy_recovery_required=1",
        "UPDATE agent_versions SET resolved_spec_hash='wrong'",
        "UPDATE run_steps SET safe_metadata=json_set(safe_metadata,'$.model','other')",
        "UPDATE run_steps SET safe_metadata=json_set(safe_metadata,'$.output_tokens',json('true'))",
        "UPDATE agent_run_events SET event_id='duplicate'",
        "UPDATE agent_run_events SET event_type='run.failed' WHERE sequence=11",
        "UPDATE agent_run_events SET payload='{}' WHERE sequence=7",
        "DELETE FROM agent_run_events WHERE event_type='message.completed'",
        "DELETE FROM agent_run_events WHERE event_type='run.completed'",
    ],
)
def test_broken_coach_evidence(db, mutation):
    db.exec_driver_sql(mutation)
    with pytest.raises((NoResultFound, ValueError)):
        check(db, **TEXT)


@pytest.mark.parametrize(
    "mutation",
    [
        "status='UNKNOWN_OUTCOME'",
        "finished_at=NULL",
        "charged_cny='0'",
        "estimated_cny='1', charged_cny='1'",
        "profile_hash='other'",
        "thread_id='other'",
        "metrics=json_set(metrics,'$.usage_complete',1)",
        "metrics=json_set(metrics,'$.script_matched',json('false'))",
        "metrics=json_set(metrics,'$.elapsed_ms',10)",
        "metrics=json_set(metrics,'$.output_bytes',0)",
        "metrics=json_set(metrics,'$.expert_first_token_ms',-1)",
        "metrics=json_set(metrics,'$.tts_finished',0)",
        "metrics=json_set(metrics,'$.failure_code','private')",
    ],
)
def test_broken_voice_evidence(db, mutation):
    db.exec_driver_sql("UPDATE voice_turns SET " + mutation)
    with pytest.raises((NoResultFound, ValueError)):
        check(db, **SINGLE)


@pytest.mark.parametrize(
    "fields",
    [
        {},
        TEXT | SINGLE,
        BY_KEY | SINGLE,
        {"voice_singleton": 1},
        {"voice_request_id": "F" * 32},
        TEXT | {"synthetic": 1},
        TEXT | {"extra": "private"},
        {"run_id": str(UUID(int=0))},
        TEXT | {"other_subject_id": SUBJECT},
        SINGLE | {"other_conversation_id": CONV},
    ],
)
def test_strict_request(fields):
    assert proof.prove(raw(fields), {}) == (2, {"passed": False, "error": "invalid_input"})


def test_duplicate_key_size_and_private_error(monkeypatch):
    for data in (raw(TEXT)[:-1] + b',"synthetic":true}', b" " * 4097, b"\xff"):
        assert proof.prove(data, {})[0] == 2

    def fail(*args, **kwargs):
        assert kwargs["hide_parameters"]
        raise RuntimeError("private " + RUN)

    monkeypatch.setattr(proof, "create_engine", fail)
    env = PINS | {"AGENTHUB_DATABASE_URL": "postgresql://"}
    assert proof.prove(raw(TEXT), env) == (1, {"passed": False, "error": "unverified"})


def test_read_only_transaction_and_cleanup(db, monkeypatch):
    engine, connection = MagicMock(), MagicMock(wraps=db)
    engine.connect.return_value.__enter__.return_value = connection
    monkeypatch.setattr(proof, "create_engine", lambda *args, **kwargs: engine)
    env = PINS | {"AGENTHUB_DATABASE_URL": "postgresql://"}
    connection.exec_driver_sql.side_effect = lambda _: None
    db.connection.driver_connection.create_function("set_config", 3, lambda _, ws, local: ws)
    db.exec_driver_sql("PRAGMA query_only=ON")
    code, report = proof.prove(raw(TEXT), env)
    assert code == 0 and report["execution_id"] == digest(RUN)
    calls = connection.method_calls
    assert calls[0].args[0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
    assert calls[1].args[0].startswith("SET LOCAL statement_timeout")
    assert "app.workspace_id" in str(calls[2].args[0]) and calls[2].args[1] == {"ws": WS}
    assert not connection.commit.called
    engine.dispose.assert_called_once()


def test_controls_cannot_switch_target_to_another_valid_voice(db):
    db.exec_driver_sql("INSERT INTO voice_turns SELECT * FROM voice_turns")
    db.execute(
        text("""UPDATE voice_turns SET id=:id, request_key_hash=:key, conversation_id=:c,
                thread_id=(SELECT thread_id FROM coach_bindings WHERE conversation_id=:c)
                WHERE rowid=2"""),
        dict(id=uid(), key=digest(uid()), c=OTHER),
    )
    assert check(db, **SINGLE, **CONTROLS)["execution_id"] == digest(VOICE)
    assert check(db, **SINGLE, conversation_id=OTHER)["execution_id"] != digest(VOICE)
    with pytest.raises(NoResultFound):
        check(db, **BY_KEY, conversation_id=OTHER)


def test_invisible_final_rejected_even_when_stream_matches(db):
    answer = "\n\t\u200b\ufeff"
    db.execute(text("UPDATE agent_runs SET final_output=:value"), {"value": answer})
    db.execute(
        text(
            "UPDATE agent_run_events SET payload=json_set(payload,'$.output',:value)"
            " WHERE event_type='run.completed'"
        ),
        {"value": answer},
    )
    with pytest.raises(NoResultFound):
        check(db, **TEXT)
