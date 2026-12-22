"""Join frozen labels only after blind judging. No API or network access."""

import argparse
import statistics
from pathlib import Path

from .audit import cost, observed, read
from .run import digest


def load_judgments(decode, grades):
    flags = {}
    for row in grades:
        tag = row["tag"]
        if tag not in decode or type(row["ok"]) is not bool:
            raise ValueError("bad verdict")
        pair = tuple(decode[tag])
        if pair in flags or row["intent"] not in {"tech", "social", "control", "other"}:
            raise ValueError("duplicate or invalid grade")
        flags[pair] = row
    if len(flags) != len(decode):
        raise ValueError("incomplete grades")
    return flags


def score(folder, key_path):
    manifest = read(folder / "manifest.json")
    if digest(key_path.read_bytes()) != manifest["key"]:
        raise ValueError("key mismatch")
    key = {v["id"]: v["intent"] for v in read(key_path)}
    if set(key) != set(manifest["pcm"]):
        raise ValueError("id drift")
    grades = load_judgments(read(folder / "decode.json"), read(folder / "judge.json"))
    data = dict(observed(folder))
    if set(data) != {q + a for q in key for a in "ABC"}:
        raise ValueError("missing observations")
    for arm in "ABC":
        receipts = []
        for q, intended in key.items():
            stem = q + arm
            row = data[stem]
            ok = row["status"] == "ok"
            if ok and (row["audio_sha"] != manifest["pcm"][q] or row["arm"] != arm):
                raise ValueError("unexpected pairing")
            spoken = grades[stem, "spoken"] if ok else {"ok": False, "intent": "other"}
            draft = grades[stem, "draft"] if row.get("draft") else {}
            receipts.append(
                {
                    "id": q,
                    "arm": arm,
                    "target": intended,
                    "complete": int(ok),
                    "behavior": int(spoken["intent"] == intended),
                    "observed": spoken["intent"],
                    "correct": int(spoken["ok"]),
                    "intent": row.get("intent"),
                    "route": row.get("route"),
                    "expert": bool(row.get("expert_usage")),
                    "draft": draft.get("ok"),
                    "faithful_text": row.get("draft") == row.get("said") if draft else None,
                    "retrieved": bool(row.get("cards")),
                    "sound": row.get("sound_ms"),
                    "audio": row.get("events", {}).get("audio"),
                    "setup": row.get("setup_ms"),
                    "amount": cost(row),
                }
            )
        yield arm, receipts


def describe(rows):
    tech = [r for r in rows if r["target"] == "tech"]
    plain = [r for r in rows if r["target"] != "tech"]
    drafts = [r for r in rows if r["draft"] is not None]

    def latency(items, field):
        values = [r[field] for r in items if r[field] is not None]
        return round(statistics.median(values), 1) if values else None

    return dict(
        n=len(rows),
        completed=sum(r["complete"] for r in rows),
        behavior=sum(r["behavior"] for r in rows),
        classified=sum(r["intent"] == r["target"] for r in rows)
        if any(r["intent"] for r in rows)
        else None,
        tech_n=len(tech),
        tech_pass=sum(r["correct"] for r in tech),
        tech_expert=sum(r["expert"] for r in tech),
        nontech_expert=sum(r["expert"] for r in plain),
        simple_pass=sum(r["correct"] for r in plain),
        draft_n=len(drafts),
        draft_pass=sum(r["draft"] for r in drafts),
        draft_graded_pass_to_spoken_fail=sum(r["draft"] and not r["correct"] for r in drafts),
        same_text=sum(r["faithful_text"] for r in drafts),
        retrieved_tech=sum(r["retrieved"] for r in tech),
        tech_ms=latency(tech, "sound"),
        simple_ms=latency(plain, "sound"),
        server_ms=latency(rows, "audio"),
        all_ms=latency(rows, "sound"),
        setup_ms=latency(rows, "setup"),
        mean_yuan=round(sum(r["amount"] for r in rows) / len(rows), 6),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("key", type=Path)
    args = parser.parse_args()
    for arm, rows in score(args.folder, args.key):
        print(arm, describe(rows))
