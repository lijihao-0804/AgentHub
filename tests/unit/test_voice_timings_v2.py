"""Browser timing evidence at the real voice WebSocket and settlement boundaries."""

import asyncio

import pytest

from apps.api.routes import voice
from packages.voice.ledger import safe_metrics
from tests.unit import test_voice_transport as transport

lab = transport.lab
_CLIENT_TIMES = {"endpoint_ms", "first_sound_ms", "local_silence_ms"}


def _input(ws, size=3200):
    assert ws.receive_json()["type"] == "ready"
    ws.send_bytes(b"\x08\x00" * (size // 2))


def _protocol_error(ws):
    assert transport.until(ws, "error") == {"type": "error", "code": "VOICE_UNAVAILABLE"}


async def _stalled_asr(frames, usage):
    # Keep ASR from consuming frames, with a short deadline if the reader regresses.
    async with asyncio.timeout(3):
        await asyncio.Event().wait()


def _failed_metrics(lab):
    metrics = transport.result(lab, "FAILED")["metrics"]
    assert metrics["failure_code"] == "protocol"
    assert "local_silence_ms" not in metrics
    return metrics


def test_manual_commit_without_reports_has_no_inferred_client_timings(lab):
    with lab.open() as ws:
        transport.start(ws)
        transport.until(ws, "pcm")
        transport.until(ws, "done")
    metrics = transport.result(lab, "SUCCEEDED")["metrics"]
    assert metrics["server_audio_ms"] >= 0
    assert _CLIENT_TIMES.isdisjoint(metrics)


@pytest.mark.parametrize(("endpoint", "first_sound"), [(0, 120000), (10000, 0)])
def test_endpoint_and_first_sound_are_independent_on_success(lab, endpoint, first_sound):
    with lab.open() as ws:
        _input(ws)
        ws.send_json({"type": "commit", "endpoint_ms": endpoint})
        transport.until(ws, "pcm")
        ws.send_json({"type": "mute", "local_silence_ms": 14})
        ws.send_json({"type": "playback", "first_sound_ms": first_sound})
        transport.until(ws, "done")
    metrics = transport.result(lab, "SUCCEEDED")["metrics"]
    assert "local_silence_ms" not in metrics
    assert "failure_code" not in metrics
    for key, expected in (("endpoint_ms", endpoint), ("first_sound_ms", first_sound)):
        assert type(metrics[key]) is int and metrics[key] == expected
        assert safe_metrics(metrics)[key] == expected


@pytest.mark.parametrize("silence", [None, 0, 5000])
def test_only_explicit_mute_and_cancel_supply_local_silence(lab, silence):
    with lab.open() as ws:
        _input(ws)
        ws.send_json({"type": "commit", "endpoint_ms": 413})
        transport.until(ws, "pcm")
        ws.send_json({"type": "playback", "first_sound_ms": 97})
        if silence is not None:
            ws.send_json({"type": "mute", "local_silence_ms": silence})
        ws.send_json({"type": "cancel"})
        assert transport.until(ws, "cancelled") == {"type": "cancelled"}
    metrics = transport.result(lab, "CANCELLED")["metrics"]
    assert metrics["failure_code"] == "cancelled"
    assert metrics["endpoint_ms"] == 413 and metrics["first_sound_ms"] == 97
    if silence is None:
        assert "local_silence_ms" not in metrics
    else:
        assert type(metrics["local_silence_ms"]) is int
        assert safe_metrics(metrics)["local_silence_ms"] == silence


@pytest.mark.parametrize(
    "wire",
    [
        *(
            '{"type":"commit","endpoint_ms":' + value + "}"
            for value in ("-1", "10001", "true", "false", "1.0", "1e2", '"123"', "null", "[]", "{}")
        ),
        '{"type":"commit","endpoint_ms":1,"endpoint_ms":1}',
        r'{"type":"commit","endpoint_ms":1,"endpoint\u005fms":2}',
        '{"type":"commit","type":"commit","endpoint_ms":1}',
        '{"type":"commit","endpoint_ms":1,"first_sound_ms":7}',
        '{"type":"commit","endpoint_ms":1,"local_silence_ms":7}',
        '{"type":"commit","endpoint_ms":1,"server_audio_ms":7}',
        '{"type":"commit","endpoint_ms":1,"asr_final_ms":7}',
        '{"type":"commit","endpoint_ms":1,"failure_code":"cancelled"}',
        '{"type":"cancel","endpoint_ms":1}',
        '{"type":"endpoint","endpoint_ms":1}',
    ],
)
def test_invalid_command_cannot_commit_or_supply_evidence(lab, wire):
    with lab.open() as ws:
        _input(ws)
        ws.send_text(wire)
        _protocol_error(ws)
    metrics = _failed_metrics(lab)
    assert (_CLIENT_TIMES | {"server_audio_ms", "asr_final_ms"}).isdisjoint(metrics)
    assert metrics["output_bytes"] == 0
    assert set(lab.provider.calls) <= {"asr"}


@pytest.mark.parametrize("full", [False, True], ids=["short-input", "full-queue"])
def test_rejected_commit_never_records_endpoint(lab, monkeypatch, full):
    if full:
        # Hold ASR before its first read so the queue leaves no room for EOF.
        monkeypatch.setattr(lab.provider, "recognize", _stalled_asr)
    with lab.open() as ws:
        _input(ws, 640 if full else 3198)
        if full:
            for _ in range(voice._ASR_QUEUE_FRAMES - 1):
                ws.send_bytes(bytes(640))
        ws.send_json({"type": "commit", "endpoint_ms": 412})
        _protocol_error(ws)
    metrics = _failed_metrics(lab)
    assert {key: metrics[key] for key in _CLIENT_TIMES & metrics.keys()} == {}


@pytest.mark.parametrize(
    "report",
    [{"type": "playback", "first_sound_ms": 0}, {"type": "mute", "local_silence_ms": 0}],
)
def test_commit_alone_does_not_authorize_playback_or_mute(lab, monkeypatch, report):
    monkeypatch.setattr(lab.provider, "recognize", _stalled_asr)
    with lab.open() as ws:
        transport.start(ws)
        ws.send_json(report)
        _protocol_error(ws)
    metrics = _failed_metrics(lab)
    assert metrics["output_bytes"] == 0
    assert _CLIENT_TIMES.isdisjoint(metrics)


@pytest.mark.parametrize(
    "wire",
    [
        '{"type":"commit","endpoint_ms":501}',
        '{"type":"playback","first_sound_ms":9,"endpoint_ms":501}',
        '{"type":"mute","local_silence_ms":5,"endpoint_ms":501}',
        '{"type":"cancel","endpoint_ms":501}',
        '{"type":"playback","first_sound_ms":8,"first_sound_ms":9}',
        '{"type":"mute","local_silence_ms":4,"local_silence_ms":5}',
        '{"type":"playback","first_sound_ms":9,"server_audio_ms":501}',
        '{"type":"mute","local_silence_ms":5001}',
        '{"type":"mute","local_silence_ms":true}',
        '{"type":"mute","local_silence_ms":1.0}',
        '{"type":"mute","local_silence_ms":-1}',
    ],
)
def test_output_does_not_authorize_late_endpoint_or_invalid_reports(lab, wire):
    with lab.open() as ws:
        transport.start(ws)
        transport.until(ws, "pcm")
        ws.send_text(wire)
        _protocol_error(ws)
    assert _CLIENT_TIMES.isdisjoint(_failed_metrics(lab))


@pytest.mark.parametrize(
    ("kind", "key"), [("playback", "first_sound_ms"), ("mute", "local_silence_ms")]
)
def test_repeated_report_cannot_replace_evidence_or_simulate_cancellation(lab, kind, key):
    with lab.open() as ws:
        _input(ws)
        ws.send_json({"type": "commit", "endpoint_ms": 101})
        transport.until(ws, "pcm")
        ws.send_json({"type": kind, key: 17})
        ws.send_json({"type": kind, key: 999})
        _protocol_error(ws)
    metrics = _failed_metrics(lab)
    assert metrics.get("endpoint_ms") in (None, 101)
    if kind == "playback":
        assert metrics.get("first_sound_ms") in (None, 17)
    else:
        assert "first_sound_ms" not in metrics


def test_recommit_after_mute_cannot_replace_endpoint_or_attest_to_a_stop(lab):
    with lab.open() as ws:
        _input(ws)
        ws.send_json({"type": "commit", "endpoint_ms": 125})
        transport.until(ws, "pcm")
        ws.send_json({"type": "mute", "local_silence_ms": 11})
        ws.send_json({"type": "commit", "endpoint_ms": 789})
        _protocol_error(ws)
    metrics = _failed_metrics(lab)
    assert metrics.get("endpoint_ms") in (None, 125)
    assert "first_sound_ms" not in metrics
