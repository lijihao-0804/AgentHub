"""Resealed in-memory PCM fixtures for the IF station playback contract."""

import io
import json
import struct
import wave
from hashlib import sha256

import pytest

from scripts.interviewforge_v3_capture import read_observation
from tests.unit.test_ifv3_capture import _write


def _wav(peak=151, *, channels=1, width=2, rate=24000, frames=48):
    out = io.BytesIO()
    with wave.open(out, "wb") as stream:
        stream.setparams((channels, width, rate, 0, "NONE", "not compressed"))
        pcm = bytearray(frames * channels * width)
        if frames:
            struct.pack_into("<h", pcm, len(pcm) - 2, peak)
        stream.writeframes(pcm)
    return out.getvalue()


def _capture(root, audio, *, duration=None, typed=True, brief=None):
    args, version, folder = _write(root, "VOICE", brief)
    entry, proof = args[-2:]
    if typed:
        proof.update(kind="voice", match="singleton", metrics={"first_sound_ms": 220})
    row = json.loads((folder / "evidence.json").read_bytes())
    if duration is not None:
        row["playback"]["recorded_ms"] = duration
    for name, data in (("playback.wav", audio), ("evidence.json", json.dumps(row).encode())):
        (folder / name).write_bytes(data)
        entry["files"][name] = sha256(data).hexdigest()
    (folder / "receipt.json").write_bytes(json.dumps(entry).encode())
    return read_observation(*args, agent_version_id=version)


@pytest.mark.parametrize("peak,brief", [(151, None), (-151, "synthetic role"), (-32768, None)])
def test_station_peak_and_duration(tmp_path, peak, brief):
    obs = _capture(tmp_path, _wav(peak), duration=2, brief=brief)
    assert obs.status == "FINAL" and obs.first_sound_ms == 219


def test_older_recording_without_duration_still_decodes(tmp_path):
    assert _capture(tmp_path, _wav()).status == "FINAL"


def test_two_byte_storage_does_not_imply_pcm16(tmp_path):
    data = bytearray(_wav())
    struct.pack_into("<H", data, 34, 12)
    with pytest.raises(ValueError, match="Invalid station evidence"):
        _capture(tmp_path, data)


@pytest.mark.parametrize(
    "audio",
    [
        b"invalid",
        _wav(frames=0),
        _wav(0),
        _wav(150),
        _wav(-150),
        _wav(channels=2),
        _wav(rate=16000),
        _wav(width=1),
        _wav()[:-2],
        _wav()[:40] + struct.pack("<I", 98) + _wav()[44:],
        _wav()[:40] + struct.pack("<I", 95) + _wav()[44:],
    ],
    ids=[
        "invalid",
        "empty",
        "silent",
        "low",
        "negative",
        "stereo",
        "rate",
        "width",
        "truncated",
        "short-read",
        "odd",
    ],
)
def test_resealed_bad_wav_rejected_even_without_duration(tmp_path, audio):
    with pytest.raises(ValueError, match="Invalid station evidence"):
        _capture(tmp_path, audio)


@pytest.mark.parametrize("duration", [3, 2.0, True])
def test_duration_must_match_pcm(tmp_path, duration):
    with pytest.raises(ValueError, match="Invalid station evidence"):
        _capture(tmp_path, _wav(), duration=duration)


def test_station_metadata_also_requires_decode_without_proof_kind(tmp_path):
    with pytest.raises(ValueError, match="Invalid station evidence"):
        _capture(tmp_path, _wav(0), duration=2, typed=False)
