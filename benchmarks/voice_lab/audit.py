"""Local-only blind exports and cost reconstruction for synthetic QA."""

import argparse
import json
import math
import secrets
import statistics
import wave
from pathlib import Path

from .run import OUT, RATES, digest, dump


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def cost(row):
    """Yuan, peak list price without cache discount. Reserve ASR on Omni as well."""
    amount = 0
    if row.get("arm") == "C":
        amount += sum(u["characters"] for u in row["usage"] if u) * RATES["tts_character"]
    else:
        for u in row.get("usage", []):
            if not u:
                continue
            if "characters" in u:
                amount += u["characters"] * RATES["tts_character"]
                continue
            inputs = u["input_tokens_details"]
            outputs = u["output_tokens_details"]
            counts = [
                inputs.get("text_tokens", 0),
                inputs.get("audio_tokens", 0),
                outputs.get("text_tokens", 0),
                outputs.get("audio_tokens", 0),
            ]
            amount += (
                sum(x * y for x, y in zip(counts, RATES["omni_per_million"], strict=True)) / 1e6
            )
    for usage in (row.get("expert_usage"), row.get("classifier_usage")):
        if not usage:
            continue
        a, b = RATES["expert_peak_per_million"]
        amount += (a * usage["prompt_tokens"] + b * usage["completion_tokens"]) / 1e6
    duration = row.get("asr_usage", {}).get("duration", math.ceil(row.get("input_s", 0)))
    return amount + duration * RATES["asr_s"]


def observed(folder):
    for path in sorted(folder.glob("*.json")):
        if path.stem.endswith(tuple("ABC")) and "." not in path.stem:
            yield path.stem, read(path)


def summarize(folder):
    data = list(observed(folder))
    result = {}
    for arm in "ABC":
        rows = [v for k, v in data if k.endswith(arm)]
        if not rows:
            continue
        stats = {
            "n": len(rows),
            "ok": sum(x["status"] == "ok" for x in rows),
            "yuan": round(sum(map(cost, rows)), 6),
        }
        for key in ("sound_ms", "setup_ms", "output_s", "mute_ack_ms", "cancel_ack_ms"):
            times = [r[key] for r in rows if key in r]
            if times:
                stats[key] = [round(statistics.median(times), 2), max(times)]
        result[arm] = stats
    seconds = 0
    for path in folder.glob("*.listen.json"):
        with wave.open(str(path.with_suffix("").with_suffix(".wav"))) as f:
            seconds += math.ceil(f.getnframes() / f.getframerate())
    result["listen_yuan"] = round(seconds * RATES["listen_s"], 6)
    return result


def blind(folder):
    report = read(folder / "manifest.json")
    seen = read(OUT / ("exposure-" + report["dataset"] + ".json"))
    if report != seen:
        raise ValueError("invalid exposure")
    rows = dict(observed(folder))
    expected = {q + a for q in report["pcm"] for a in "ABC"}
    if set(rows) != set(report["order"]) or set(rows) != expected or len(rows) not in (21, 30):
        raise ValueError("incomplete run")
    mapping = {}
    candidates = []
    for stem, row in rows.items():
        q = stem[:-1]
        samples = {}
        if row["status"] == "ok":
            if row["audio_sha"] != report["pcm"][q] or row["arm"] != stem[-1]:
                raise ValueError("unpaired input")
            audio = folder / (stem + ".wav")
            if digest(audio.read_bytes()) != read(audio.with_suffix(".listening"))["sha"]:
                raise ValueError("unpaired recording")
            samples["spoken"] = read(audio.with_suffix(".listen.json"))["text"]
        if row.get("draft"):
            samples["draft"] = row["draft"]
        for channel, text in samples.items():
            tag = secrets.token_hex(6)
            mapping[tag] = [stem, channel]
            candidates.append(dict(tag=tag, id=q, text=text))
    secrets.SystemRandom().shuffle(candidates)
    dump(folder / "decode.json", mapping)
    dump(folder / "blind.json", candidates)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("--blind", action="store_true")
    args = parser.parse_args()
    if args.blind:
        blind(args.folder)
    print(json.dumps(summarize(args.folder), ensure_ascii=False))
