"""Offline receipts only. No service, credentials, database or provider required."""

import io
import json
from unittest.mock import MagicMock
from uuid import UUID

import httpx
import pytest

from scripts import coach_receipts as receipts


def uid(n):
    return str(UUID(int=n))


@pytest.fixture
def sample():
    site, rows = [], []
    for n in range(1, 4):
        key = dict(
            subject=uid(1),
            conversation_id=uid(2),
            thread_id=uid(3),
            turn_id=uid(n + 10),
            run_id=uid(n + 20),
            client_token=f"{n:032x}",
        )
        site.append(
            dict(
                key,
                request_id=f"site-{n}",
                backend="agenthub",
                settlements=1,
                quota_debits=1,
                assistant_messages=1,
            )
        )
        rows.append(
            dict(
                key,
                sequence=n,
                agent_version_id=uid(4),
                kind="MODEL",
                runs=3,
                turns=3,
                calls=3,
                model_step_count=1,
                status="SUCCEEDED",
                step_status="SUCCEEDED",
                final_output="合成终稿",
                total_input_tokens=15,
                total_output_tokens=5,
                safe_metadata=dict(
                    provider="deepseek",
                    model="flash",
                    usage_source="generation",
                    input_tokens=15,
                    output_tokens=5,
                ),
            )
        )
    replay = dict(
        key,
        request_id="site-3",
        same_input=True,
        status=200,
        extra_quota_debits=0,
        extra_settlements=0,
    )
    data = dict(site=site, replay=replay, other_subject=uid(5), other_conversation_id=uid(6))
    return receipts.parse(json.dumps(data).encode()), rows


def transport(fault, calls):
    def handle(request):
        assert request.method == "GET"
        assert str(request.url).startswith(receipts._ROOT)
        calls.append(str(request.url))
        assert f"/runs/{uid(23)}" in request.url.path
        other = request.headers["X-Coach-Subject"] == uid(5)
        if other or uid(6) in request.url.path:
            error = dict(
                code="THREAD_NOT_FOUND" if other else "AGENT_RUN_NOT_FOUND",
                message="The thread was not found." if other else "The agent run was not found.",
                request_id=request.headers["X-Request-ID"],
            )
            if fault == "leak":
                error["output"] = "合成终稿"
            return httpx.Response(200 if fault == "authorized" else 404, json={"error": error})
        if not request.url.path.endswith("/stream"):
            return httpx.Response(
                200,
                json=dict(
                    id=uid(23),
                    thread_id=uid(3),
                    agent_version_id=uid(4),
                    status="SUCCEEDED",
                    final_output="wrong" if fault == "owner" else "合成终稿",
                ),
            )
        cursor = request.url.params["after_sequence"]
        assert cursor in ("0", "2")
        kind = "run.started" if cursor == "0" else "run.completed"
        event = dict(
            type=kind,
            run_id=uid(22 if fault == "wrong_run" else 23),
            sequence=2 if cursor == "0" or fault == "cursor" else 8,
            payload=dict(status="SUCCEEDED", output="bad" if fault == "final" else "合成终稿"),
        )
        stream = f": heartbeat\r\n\r\nevent: {kind}\r\ndata: {json.dumps(event)}\r\n\r\n"
        if fault == "partial":
            stream = stream.rstrip()
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream; charset=utf-8"}, content=stream
        )

    return httpx.MockTransport(handle)


def test_completed_receipt(sample):
    calls = []
    with httpx.Client(base_url=receipts._ROOT, transport=transport(None, calls)) as client:
        result = receipts.verify(*sample, client)
    assert result == dict(
        passed=True,
        synthetic=False,
        turns=3,
        model_steps=3,
        input_tokens=45,
        output_tokens=15,
        errors={},
    )
    assert len(calls) == 5 and calls[-1].endswith("after_sequence=2")


@pytest.mark.parametrize(
    "fault", ["leak", "authorized", "wrong_run", "owner", "partial", "cursor", "final"]
)
def test_http_gate(sample, fault):
    with httpx.Client(base_url=receipts._ROOT, transport=transport(fault, [])) as client:
        if fault in {"cursor", "final"}:
            assert receipts.verify(*sample, client)["errors"] == {"resume": 1}
        else:
            with pytest.raises((ValueError, StopIteration)):
                receipts.verify(*sample, client)


@pytest.mark.parametrize(
    "changes",
    [
        {"calls": 4},
        {"runs": 4},
        {"turns": 4},
        {"model_step_count": 2},
        {"client_token": "f" * 32},
        {"turn_id": uid(55)},
        {"status": "RUNNING"},
        {"step_status": "FAILED"},
        {"total_input_tokens": 10},
        {"thread_id": uid(70)},
    ],
)
def test_invalid_database_evidence_before_http(sample, changes):
    sample[1][-1].update(changes)
    with pytest.raises(ValueError):
        receipts.verify(*sample, None)


@pytest.mark.parametrize(
    "key,value", [("provider", "mock"), ("model", "fake"), ("usage_source", "replay")]
)
def test_no_simulated_generation(sample, key, value):
    sample[1][0]["safe_metadata"][key] = value
    with pytest.raises(ValueError):
        receipts.verify(*sample, None)


@pytest.mark.parametrize(
    "key,value",
    [
        ("run_id", uid(21)),
        ("same_input", False),
        ("extra_settlements", 1),
        ("extra_runs", 0),
        ("client_token", "a" * 32),
        ("status", True),
        ("input_text", "private"),
    ],
)
def test_replay_must_match(sample, key, value):
    data, _ = sample
    data["replay"][key] = value
    with pytest.raises(ValueError):
        receipts.parse(json.dumps(data).encode())


def test_full_v2_replay_cannot_override_extra_run(sample):
    data, rows = sample
    data["replay"].update(extra_runs=0, extra_model_calls=0)
    parsed = receipts.parse(json.dumps(data).encode())
    rows[2]["runs"] = 4
    with pytest.raises(ValueError):
        receipts.verify(parsed, rows, None)
    data["replay"]["extra_model_calls"] = 1
    with pytest.raises(ValueError):
        receipts.parse(json.dumps(data).encode())


def test_read_only_snapshot(monkeypatch, sample):
    engine = MagicMock()
    db = engine.connect.return_value.__enter__.return_value
    monkeypatch.setattr(receipts, "create_engine", lambda *a, **kw: engine)
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", "postgresql+asyncpg://offline.invalid/example")
    for k in ("WORKSPACE", "AGENT", "ACTOR"):
        monkeypatch.setenv(f"AGENTHUB_COACH_{k}_ID", uid(100))
    receipts.read_rows(sample[0])
    assert [c[0] for c in db.method_calls] == ["exec_driver_sql", "execute"]
    assert "READ ONLY" in db.exec_driver_sql.call_args.args[0]
    sql, params = db.execute.call_args.args
    assert str(sql).strip().startswith("SELECT") and params["thread"] == UUID(uid(3))
    engine.dispose.assert_called_once()


def test_cli_redacts_failure(monkeypatch, sample, capsys):
    monkeypatch.setattr(receipts.sys, "argv", ["coach_receipts"])
    monkeypatch.setattr(
        receipts.sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(sample[0]).encode()))
    )
    monkeypatch.setattr(receipts, "read_rows", MagicMock(side_effect=RuntimeError("private")))
    assert receipts.main() == 1
    out, err = capsys.readouterr()
    assert json.loads(out) == {"passed": False, "errors": {"database_evidence": 1}}
    assert not err
