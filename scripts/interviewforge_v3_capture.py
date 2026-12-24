"""Verify a restricted IF station bundle against the operator schedule and the AH readback.

The station index must arrive from the trusted synthetic browser driver. Never pass an
arbitrary browser-uploaded directory. Only observations and digests progress to the join.
"""

from __future__ import annotations

import hashlib
import io
import json
import struct
import wave
from pathlib import Path
from uuid import UUID

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.interactive_selection import _selected_block
from scripts.interviewforge_v3 import Observation, Slot
from scripts.interviewforge_v3_receipts import _file_hash, _local_stat

_KIND = {"COACH": "text", "INTERACTIVE_UI": "ui", "VOICE": "voice"}


def _require(ok):
    if not ok:
        raise ValueError("Invalid station evidence.")


def _sha(content):
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _verify_playback(data: bytes, playback: dict) -> None:
    """Mirror the station's post-gain WAV export, not the uploaded microphone stream."""
    _require(int.from_bytes(data[4:8], "little") == len(data) - 8)
    # wave rounds 9..16 bits up to two bytes. Check the actual fmt declaration,
    # allowing padded ancillary chunks before it.
    offset = 12
    while data[offset : offset + 4] != b"fmt ":
        _require(offset + 8 <= len(data))
        size = int.from_bytes(data[offset + 4 : offset + 8], "little")
        offset += 8 + size + (size % 2)
    _require(data[offset + 20 : offset + 24] == struct.pack("<HH", 2, 16))
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            _require(
                wav.getcomptype() == "NONE"
                and wav.getnchannels() == 1
                and wav.getsampwidth() == 2
                and wav.getframerate() == 24_000
            )
            frames = wav.getnframes()
            # wave rounds down a partial frame and can return short reads on truncation.
            _require(0 < frames <= len(data) // 2)
            pcm = wav.readframes(frames + 1)
            _require(len(pcm) == frames * 2)
    except (wave.Error, EOFError, struct.error, OSError, RuntimeError):
        raise ValueError("Invalid station evidence.") from None
    _require(any(abs(sample) > 150 for (sample,) in struct.iter_unpack("<h", pcm)))
    if "recorded_ms" in playback:
        duration = playback["recorded_ms"]
        _require(type(duration) is int and duration == round(len(pcm) / 48))


def voice_input_hash(pcm_digest: str, brief_digest: str | None = None) -> str:
    """A shared start cue must not erase which synthetic project was actually requested."""
    for digest in (pcm_digest,) if brief_digest is None else (pcm_digest, brief_digest):
        _require(
            type(digest) is str
            and len(digest) == 64
            and all(ch in "0123456789abcdef" for ch in digest)
        )
    if brief_digest is None:
        return pcm_digest
    return canonical_json_hash(
        {"schema": "ifv3-brief-v1", "pcm": pcm_digest, "brief": brief_digest}
    )


def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _ui_evidence(view, cards, render, files):
    """Match the ordered browser captures to the GET projection before crediting a click."""
    if (
        type(render) is not int
        or type(view) is not dict
        or type(view.get("v")) is not int
        or view["v"] != 1
        or type(cards) is not list
        or not 1 <= len(cards) <= 4
    ):
        return False, False
    # The original compact station record carries just the version for a single card.
    compact = view.keys() == {"v"}
    if compact:
        if len(cards) != 1:
            return False, False
    elif _selected_block(view, 0) is None or len(view["blocks"]) != len(cards):
        return False, False

    interacted = False
    for i, card in enumerate(cards):
        before_image = files.get(f"block-{i}-before.png")
        after_image = files.get(f"block-{i}-after.png")
        if (
            type(card) is not dict
            or not card
            or card.get("rendered", True) is not True
            or card.get("visible", True) is not True
            or type(card.get("block", i)) is not int
            or card.get("block", i) != i
            or not before_image
        ):
            return False, False
        limit = 4096
        if not compact:
            block = view["blocks"][i]
            kind = block["type"]
            if card.get("type", kind) != kind:
                return False, False
            field = {
                "table": "rows",
                "bars": "values",
                "sequence": "items",
                "trace": "frames",
                "graph": "steps",
            }.get(kind)
            if field:
                limit = len(block[field])
        before, after = card.get("before"), card.get("after")
        if (
            type(before) is int
            and type(after) is int
            and 0 <= before < limit
            and 0 <= after < limit
            and before != after
            and after_image
            and before_image != after_image
            and card.get("clicked", True) is True
        ):
            interacted = True
    return True, interacted


def read_observation(
    root: Path, slot: Slot, channel: str, entry: dict, proof: dict, *, agent_version_id: UUID
) -> Observation:
    """root contains ah/ and station/<request_id>/. The station's original bytes stay local."""
    request_id = str(slot.request_id)
    kind = _KIND[channel]
    _require(
        entry["case_key"] == request_id
        and entry["kind"] == kind
        and entry["width"] == slot.width
        and type(entry["width"]) is int
        and entry["status"] in ("ok", "failed")
    )
    root = root.absolute()
    for parent in (*root.parents, root):
        _local_stat(parent)
    cache = {}
    prefix = f"station/{request_id}/"
    receipt = prefix + "receipt.json"
    digest = _file_hash(root, receipt, cache)

    def verified_bytes(name):
        path = root / (prefix + name)
        limit = 8 * 1024**2
        _require(path.stat().st_size <= limit)
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
        _require(len(data) <= limit)
        _require(hashlib.sha256(data).hexdigest() == cache[prefix + name])
        return data

    def load(name):
        return json.loads(verified_bytes(name).decode(), object_pairs_hook=_unique)

    _require(load("receipt.json") == entry)
    files = entry["files"]
    _require(
        3 <= len(files) <= 32 and {"evidence.json", "binding.json", "proof.json"} <= files.keys()
    )
    for name, expected in files.items():
        _require("/" not in name and name != "receipt.json")
        _require(_file_hash(root, prefix + name, cache) == expected)
    e = load("evidence.json")
    b = load("binding.json")
    identity = load("proof.json")
    _require(all(e[k] == entry[k] for k in ("case_key", "kind", "width", "status")))
    _require(identity["case_key"] == request_id)
    for field in ("subject_id", "conversation_id"):
        _require(str(UUID(identity[field])) == b[field])
    common = dict(
        request_id=slot.request_id,
        width=slot.width,
        input_hash=slot.input_hash,
        execution_id=proof["execution_id"],
        evidence_path=receipt,
        evidence_hash=digest,
    )
    if kind == "voice":
        ws, playback = e["ws"], e["playback"]
        # Voice slots hash decoded mono PCM16, not transport headers or browser resampling.
        if "brief_sha256" in e or "brief_consent" in e:
            _require(e.get("brief_consent") is True and e.get("brief_sha256") is not None)
        _require(identity.get("voice_singleton") is True)
        _require(voice_input_hash(e["source_pcm_sha256"], e.get("brief_sha256")) == slot.input_hash)
        _require(all(ws[k] == 1 for k in ("commit", "sockets", "ready", "done")))
        _require(ws["up_bytes"] > 0 and ws["down_bytes"] > 0)
        first = playback.get("first_sound_ms")
        # The product and observer use separate callbacks on the same AudioWorklet.
        # Compare the wire value with its DB projection, not with another clock origin.
        reported = ws.get("reported_ms")
        _require(reported is None or type(reported) is int and 0 <= reported <= 120_000)
        _require(proof.get("metrics", {}).get("first_sound_ms") in (None, reported))
        # Untyped offline observations predate the recorder. Every proof accepted
        # by the VOICE join has kind=voice, even when duration metadata is absent.
        if "playback.wav" in files and (
            "kind" in proof or "recorded_ms" in playback or "request_id" in b
        ):
            _verify_playback(verified_bytes("playback.wav"), playback)
        played = {"playback.wav", "playback.webm"} <= files.keys() and first is not None
        return Observation(
            **common,
            status="FINAL"
            if played and entry["status"] == "ok" and e["answer"].strip()
            else "ERROR",
            other_account_denied=e.get("peer_panel_denied") is True,
            released=playback["released"] is True and e.get("closed") is True,
            latency_ms=ws["done_ms"],
            first_sound_ms=first,
            reported_ms=reported,
        )
    _require(
        e["backend"] == "agenthub"
        and e["http"] == 200
        and _sha(e["question"]) == slot.input_hash
        and _sha(e["answer"]) == b["final_sha256"] == proof["final_output_sha256"]
        and identity["run_id"] == b["run_id"]
        and _sha(b["run_id"]) == proof["execution_id"]
        and b["version_id"] == str(agent_version_id)
        and b["attempts"] == b["assistant_messages"] == 1
        and b["quota_state"] == "charged"
    )
    times = e["timings_ms"]
    cards = e.get("components", [])
    ui = kind == "ui"
    render = times.get("renderFrame", e.get("render_ms")) if ui else None
    text_ms = times.get("answerFrame")
    end = times.get("finalFrame")
    if end is not None and render is not None:
        end = max(end, render)
    status = "FINAL" if entry["status"] == "ok" else "ERROR"
    if not e["answer"].strip():
        status = "NO_ANSWER"
    rendered = interacted = None
    if ui:
        rendered, interacted = _ui_evidence(e.get("interactive_view"), cards, render, files)
    return Observation(
        **common,
        status=status,
        final_hash=b["final_sha256"],
        other_account_denied=e.get("peer_history_denied") is True,
        rendered=rendered,
        interacted=interacted,
        latency_ms=end,
        first_text_ms=text_ms,
        render_ms=render,
    )
