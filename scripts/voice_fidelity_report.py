"""Read-only diagnostics over graded, local voice packets. Never regrade a case."""

from pathlib import Path
from uuid import UUID

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.voice_transcription import FIDELITY_VERSION, score_fidelity_v3
from scripts.voice_holdout import _check
from scripts.voice_publish_report import _evidence, _file, audit, verify

_FLAGS = (
    "number_value_changed",
    "number_notation_only",
    "unit_changed",
    "bound_changed",
    "negation_changed",
)


def _summarize(scores: dict, folder: Path) -> dict:
    totals = {
        key: dict(pairs=0, unresolved=0, **dict.fromkeys(_FLAGS, 0)) for key in ("asr", "tts")
    }
    for key, measure in scores.items():
        # Avoid interpreting dataset IDs as paths outside the audited packet.
        _check(isinstance(key, str) and key.isascii() and key.isalnum())
        source = folder / key
        _check(source.is_dir() and not source.is_symlink() and source.resolve().parent == folder)
        receipt = _file(source, "result.json")
        _check(receipt["id"] == key and canonical_json_hash(receipt) == measure["sha"])
        for lane, ref, hyp in (("asr", "question", "transcript"), ("tts", "answer", "listened")):
            if lane == "tts" and measure["outcome"] != "SUCCEEDED":
                continue
            left, right = receipt[ref], receipt[hyp]
            _check(type(left) is str and type(right) is str)
            if not left or not right:
                continue
            value = score_fidelity_v3(left, right)
            if not value["available"]:
                continue
            stats = totals[lane]
            stats["pairs"] += 1
            stats["unresolved"] += value["number_unresolved"]
            for flag in _FLAGS:
                stats[flag] += int(value[flag] is True)
    return dict(version=FIDELITY_VERSION, cases=len(scores), **totals)


def diagnose(connection, workspace_id: UUID, ledger_root: Path, packet_dir: Path, seal_id: str):
    """Verify platform and grade bindings, then compare the original synthetic pairs.

    This does not publish or alter a benchmark. Keep private per-turn text local.
    Counters are flags on pairs; sums across categories can exceed the cohort.
    """
    verify(connection, workspace_id, ledger_root, packet_dir, seal_id)
    directory = packet_dir.resolve(strict=True)
    scores, _ = _evidence(directory, audit(ledger_root, seal_id))
    return _summarize(scores, directory)
