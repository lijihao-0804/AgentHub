"""Synthetic driver bundle fixtures. No real account or media is required."""

import json
from hashlib import sha256
from uuid import uuid4

import pytest

from scripts.interviewforge_v3_capture import Slot, read_observation, voice_input_hash


def _write(root, channel, brief=None):
    voice = channel == "VOICE"
    key, version, run = uuid4(), uuid4(), str(uuid4())
    folder = root / "station" / str(key)
    folder.mkdir(parents=True)

    def h(value):
        return sha256(value.encode()).hexdigest()

    slot = Slot(request_id=key, width=390, input_hash=h("pcm" if voice else "question"))
    index = dict(case_key=str(key), kind="voice" if voice else "ui", width=390, status="ok")
    bind = dict(subject_id=str(uuid4()), conversation_id=str(uuid4()))
    ack = dict(**bind, case_key=str(key))
    row = dict(**index, answer="done")
    artifacts = {}
    if voice:
        ack.update(voice_singleton=True)
        row.update(
            source_pcm_sha256=h("pcm"),
            ws=dict(
                sockets=1,
                up_bytes=12,
                down_bytes=16,
                commit=1,
                ready=1,
                done=1,
                done_ms=1100,
                reported_ms=220,
            ),
            playback=dict(first_sound_ms=219, released=True),
            closed=True,
            peer_panel_denied=True,
        )
        if brief:
            row.update(brief_sha256=h(brief), brief_consent=True)
            slot = slot.model_copy(update={"input_hash": voice_input_hash(h("pcm"), h(brief))})
        artifacts.update({"playback.webm": "captured", "playback.wav": "decoded"})
    else:
        ack.update(run_id=run)
        bind.update(
            run_id=run,
            version_id=str(version),
            final_sha256=h("done"),
            attempts=1,
            assistant_messages=1,
            quota_state="charged",
        )
        row.update(
            question="question",
            peer_history_denied=True,
            http=200,
            backend="agenthub",
            timings_ms=dict(answerFrame=40, finalFrame=104, renderFrame=155),
            interactive_view={"v": 1},
            components=[dict(before=0, after=1)],
        )
        artifacts.update({"block-0-before.png": "first", "block-0-after.png": "second"})
    artifacts.update(
        {
            "evidence.json": json.dumps(row),
            "proof.json": json.dumps(ack),
            "binding.json": json.dumps(bind),
        }
    )
    for name, data in artifacts.items():
        (folder / name).write_bytes(data.encode())
    index["files"] = {name: h(data) for name, data in artifacts.items()}
    (folder / "receipt.json").write_text(json.dumps(index), encoding="utf8")
    proof = dict(execution_id=h(run), final_output_sha256=h("done"))
    return (root, slot, channel, index, proof), version, folder


@pytest.mark.parametrize("channel", ["INTERACTIVE_UI", "VOICE"])
def test_station_binds_nested_files_and_actual_output(tmp_path, channel):
    args, version, folder = _write(tmp_path, channel)
    row = read_observation(*args, agent_version_id=version)
    assert row.status == "FINAL" and row.other_account_denied
    if channel == "VOICE":
        assert row.first_sound_ms == 219 and row.reported_ms == 220 and row.released
        args[-1]["metrics"] = {"first_sound_ms": 219}
        with pytest.raises(ValueError):
            read_observation(*args, agent_version_id=version)
        args[-1]["metrics"] = {"first_sound_ms": 220}
        name = "playback.wav"
    else:
        assert (row.first_text_ms, row.render_ms, row.latency_ms) == (40, 155, 155)
        assert row.rendered and row.interacted
        name = "block-0-before.png"
        with pytest.raises(ValueError):
            read_observation(*args, agent_version_id=uuid4())
    (folder / name).write_bytes(b"modified")
    with pytest.raises(ValueError):
        read_observation(*args, agent_version_id=version)


def test_common_voice_cue_cannot_swap_a_candidate_or_omit_the_brief(tmp_path):
    args, version, _ = _write(tmp_path, "VOICE", "new role")
    assert read_observation(*args, agent_version_id=version).status == "FINAL"
    root, slot, *tail = args
    pcm = sha256(b"pcm").hexdigest()
    for bad in (pcm, voice_input_hash(pcm, "0" * 64)):
        with pytest.raises(ValueError):
            read_observation(
                root, slot.model_copy(update={"input_hash": bad}), *tail, agent_version_id=version
            )
