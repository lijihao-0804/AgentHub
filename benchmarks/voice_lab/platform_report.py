"""Replay an already scored lab with the same metrics as AgentHub v2 snapshots."""

import argparse
import json
from types import SimpleNamespace as Record

from packages.evaluation.voice_metrics import KEY, voice_metrics

from .audit import read
from .run import OUT
from .score import score


def snapshots(folder, key_path):
    frozen = read(folder / "manifest.json")
    for arm, records in score(folder, key_path):
        rows = []
        for entry in records:
            q = entry["id"]
            data = read(folder / (q + arm + ".json"))
            target = {"pcm_sha256": frozen["pcm"][q], "intent": entry["target"]}
            receipt = {
                "pcm_sha256": data.get("audio_sha"),
                "completed": data["status"] == "ok",
                "intent": entry["intent"],
                "behavior": entry["observed"],
                "spoken_pass": bool(entry["correct"]),
                "draft_pass": entry["draft"],
                "expert_called": entry["expert"] if arm != "A" else None,
                "script_matched": entry["faithful_text"],
                "first_sound_ms": entry["sound"],
                "server_audio_ms": entry["audio"],
                "estimated_cny": entry["amount"] if data["status"] == "ok" else None,
            }
            rows.append((Record(observation={KEY: receipt}), Record(expected={KEY: target}), None))
        yield arm, {k: v.to_dict() for k, v in voice_metrics(rows).items()}


def disturbances(root):
    chrome = read(root / "player" / "chrome.json")
    for arm in "ABC":
        turn = read(root / ("barge2" if arm == "B" else "barge1") / (arm + ".json"))
        player = chrome["results"][arm]
        target = {
            "pcm_sha256": read(root / ("barge2" if arm == "B" else "barge1") / "manifest.json")[
                "pcm"
            ]["detail"],
            "intent": "interrupt",
        }
        receipt = {
            "pcm_sha256": turn["audio_sha"],
            "completed": turn["status"] == "interrupted" and player["ok"],
            "late_audio_blocked": player["late_blocked"],
            "local_silence_ms": player["barge_to_silence_ms"],
            "mute_ack_ms": turn["mute_ack_ms"],
        }
        rows = [(Record(observation={KEY: receipt}), Record(expected={KEY: target}), None)]
        yield arm, {k: v.to_dict() for k, v in voice_metrics(rows).items() if v.value is not None}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("site")
    args = parser.parse_args()
    from pathlib import Path

    result = {}
    for i in (1, 2):
        key = Path(args.site) / "output" / "voice-lab" / f"holdout3{i}" / "key.json"
        result[f"blind{i}"] = dict(snapshots(OUT / f"blind{i}", key))
    result["interruption"] = dict(disturbances(OUT))
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
