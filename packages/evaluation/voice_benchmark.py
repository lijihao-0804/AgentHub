"""Project one independently audited voice holdout into count-only research evidence.

The caller verifies the workspace, manifest and per-case evidence digests before
joining by original ID. This module never opens packets or changes release state.
"""

import re
from uuid import UUID

from packages.evaluation.voice_transcription import _MAX_CHARS, VERSION, score_transcript

_MODES = ("answer", "interview", "project")
_VERDICTS = {"pass": "passed", "fail": "failed", "uncertain": "uncertain", "error": "errors"}
_NONDELIVERY = {"FAILED", "ERROR", "CANCELLED", "UNKNOWN_OUTCOME", "TIMEOUT"}
_SCORE_KEYS = {
    "id",
    "expected",
    "actual",
    "asr",
    "tts",
    "topic",
    "sha",
    "audio_ms",
    "listen_s",
    "outcome",
}
_UNAVAILABLE = score_transcript("", "")


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("Invalid voice benchmark evidence")


def _digest(value: str, size: int = 64) -> str:
    _require(type(value) is str and re.fullmatch(rf"[a-f0-9]{{{size}}}", value) is not None)
    return value


def _identifier(value: str) -> str:
    _require(type(value) is str and len(value) == 36)
    try:
        parsed = UUID(value)
    except ValueError:
        raise ValueError("Invalid voice benchmark identifier") from None
    _require(parsed.int != 0 and str(parsed) == value)
    return value


def _metadata(binding: dict, seal_id: str, total: int) -> dict:
    _require(type(binding) is dict and _digest(seal_id) == binding.get("manifest_hash"))
    _require(type(binding.get("count")) is int and binding["count"] == total > 0)
    _identifier(binding.get("workspace_id"))
    # The cancelled run recorded exposure only. Its status is not a case verdict.
    for key, expected in (
        ("executor", "external-voice"),
        ("split", "HOLDOUT"),
        ("purpose", "HOLDOUT_VALIDATION"),
        ("dataset_status", "PUBLISHED"),
        ("experiment_status", "READY"),
        ("run_status", "CANCELLED"),
        ("platform_case_results", 0),
        ("exposure_index", 1),
        ("used_exposures", 1),
        ("max_exposures", 1),
    ):
        _require(type(binding.get(key)) is type(expected) and binding[key] == expected)
    return {
        "profile_hash": _digest(binding.get("voice_profile_hash")),
        "agent_version_id": _identifier(binding.get("agent_version_id")),
        "build": _digest(binding.get("build"), 40),
        "experiment_id": _identifier(binding.get("experiment_id")),
        "dataset_hash": _digest(binding.get("dataset_hash")),
        "evaluator_hash": _digest(binding.get("evaluator_hash")),
        "seal_id": seal_id,
    }


def _empty_counts() -> dict[str, int]:
    return dict(
        pairs=0, errors=0, chars=0, terms=0, term_hits=0, number_changed=0, negation_changed=0
    )


def _count(value: int, maximum: int) -> int:
    _require(type(value) is int and 0 <= value <= maximum)
    return value


def _ratio(value: float | None, numerator: int, denominator: int) -> None:
    if denominator:
        _require(type(value) in (float, int) and value == numerator / denominator)
    else:
        _require(value is None)


def _add_pair(counts: dict[str, int], pair: dict | None) -> None:
    if pair is None:
        return
    _require(type(pair) is dict and type(pair.get("available")) is bool)
    if not pair["available"]:
        _require(all(k in _UNAVAILABLE and v == _UNAVAILABLE[k] for k, v in pair.items()))
        return

    _require(pair.keys() == _UNAVAILABLE.keys() and pair["version"] == VERSION)
    ref = _count(pair["reference_chars"], _MAX_CHARS)
    actual = _count(pair["actual_chars"], _MAX_CHARS)
    _require(ref > 0 and actual > 0)
    deleted = _count(pair["deletions"], ref)
    inserted = _count(pair["insertions"], actual)
    _require(ref - deleted == actual - inserted)
    substitutions = _count(pair["substitutions"], ref - deleted)
    aligned_hits = ref - deleted - substitutions
    # Levenshtein edits can exceed reference length when there are insertions.
    errors = _count(pair["char_errors"], max(ref, actual))
    _require(errors == substitutions + deleted + inserted)
    _ratio(pair["cer"], errors, ref)
    for probe in ("term", "number", "negation"):
        expected = _count(pair[f"{probe}_reference"], ref)
        observed = _count(pair[f"{probe}_actual"], actual)
        hits = _count(pair[f"{probe}_matches"], min(expected, observed, aligned_hits))
        _ratio(pair[f"{probe}_recall"], hits, expected)
        # Even zero CER can change token boundaries, e.g. adjacent numbers.
        changed = not (expected == observed == hits) if expected or observed else None
        _require(pair[f"{probe}_changed"] is changed)
        if probe == "term":
            counts["terms"] += expected
            counts["term_hits"] += hits
        elif changed:
            counts[f"{probe}_changed"] += 1
    counts["pairs"] += 1
    counts["chars"] += ref
    counts["errors"] += errors


def benchmark_gate(row: dict) -> tuple[str, list[str]]:
    total, asr, tts = row["total"], row["asr"], row["tts"]
    missing = sum(line[3] for line in row["confusion"])
    reasons = []
    if total < 10:
        reasons.append("sample")
    if missing or asr["pairs"] != total or tts["pairs"] != total:
        reasons.append("coverage")
    insufficient = bool(reasons)
    if row["errors"]:
        reasons.append("failure")
    if row["uncertain"]:
        reasons.append("uncertain")
    if row["failed"]:
        reasons.append("accuracy")
    if row["route_correct"] < total - missing:
        reasons.append("route")
    # Corpus CER per voice_transcription, with an exact, exclusive 5% boundary.
    if asr["errors"] * 20 > asr["chars"]:
        reasons.append("transcript")
    if any(p["number_changed"] or p["negation_changed"] for p in (asr, tts)):
        reasons.append("fidelity")
    return ("insufficient" if insufficient else "review" if reasons else "within"), reasons


def build_benchmark(binding: dict, seal_id: str, scores: dict, cases: dict) -> dict:
    """Join complete ID sets or reject. Missing observations never shrink the cohort."""
    _require(type(scores) is dict and type(cases) is dict and scores.keys() == cases.keys())
    row = _metadata(binding, seal_id, len(cases))
    matrix = [[0] * 4 for _ in _MODES]
    row.update(dict.fromkeys(_VERDICTS.values(), 0))
    row.update(
        total=len(cases),
        technical_passed=0,
        confusion=matrix,
        asr=_empty_counts(),
        tts=_empty_counts(),
    )
    for key, case in cases.items():
        _require(type(key) is str and bool(key) and key.strip() == key)
        _require(type(case) is dict and case.keys() == {"verdict", "evidence"})
        _digest(case["evidence"])
        verdict = case["verdict"]
        _require(type(verdict) is str and verdict in _VERDICTS)
        score = scores[key]
        _require(type(score) is dict and score.keys() <= _SCORE_KEYS and score.get("id") == key)
        # Only the audit can award a pass. A known failed delivery contradicts it.
        outcome = score.get("outcome")
        if outcome is not None:
            _require(type(outcome) is str)
            _require(verdict != "pass" or outcome.strip().upper() not in _NONDELIVERY)
        expected, actual = score.get("expected"), score.get("actual")
        _require(expected in _MODES)
        _require(actual in (*_MODES, None, "", "missing"))
        column = _MODES.index(actual) if actual in _MODES else 3
        matrix[_MODES.index(expected)][column] += 1
        row[_VERDICTS[verdict]] += 1
        if expected == "answer" and verdict == "pass":
            row["technical_passed"] += 1
        for channel in ("asr", "tts"):
            _add_pair(row[channel], score.get(channel))

    row["technical_total"] = sum(matrix[0])
    row["route_correct"] = sum(line[i] for i, line in enumerate(matrix))
    row["gate"], row["reasons"] = benchmark_gate(row)
    return row
