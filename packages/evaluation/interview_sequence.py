"""Closed, synthetic interview sequences. No model calls, recordings or text persistence.

Plan order is authoritative. Each dimension maps a stable concept ID to alternative
complete clauses, not substrings. A gap ID denotes one decision question across all
paraphrases. A correction replaces a previously declared fact or responsibility.
Optional contradictions map those same IDs to explicitly rejected claims. A frozen
rubric cannot infer open-ended entailment: unrecognized clauses abstain.

Observations contain turn_id, reply and optionally asr, playback, asr_receipt and
playback_receipt. A trusted V3 collector supplies verify_audio(turn_id, channel,
reference, transcript, receipt). It must independently check the actual recording,
direction, turn and transcript binding, including independent listen-back for output.
Only literal True admits a pair. Text, a claimed hash or a model flag alone never
proves delivery. Speech grades concern transcript fidelity, not acoustic quality.
"""

import re
import unicodedata

from packages.evaluation.voice_transcription import score_fidelity_v3, score_transcript

VERSION = "interview-sequence-v1"
_STATES = ("PASS", "FAIL", "UNKNOWN")
_DIMENSIONS = ("facts", "responsibilities", "gaps", "corrections")
_CHECKS = (*_DIMENSIONS, "non_repetition", "coverage")
_CHANNELS = ("asr", "playback")
_CHANGES = ("number_value_changed", "negation_changed", "unit_changed", "bound_changed")
_STATS = ("pairs", "reference_chars", "char_errors", "number_unresolved", *_CHANGES)
_BREAK = re.compile(r"[。！？!?;\n]|\.(?!\d)")


def _text(value):
    return type(value) is str and 0 < len(value) <= 2048 and bool(value.strip())


def _clauses(text):
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return [" ".join(s.split()) for s in _BREAK.split(normalized) if s.strip()]


def _grade(values):
    return "FAIL" if "FAIL" in values else "UNKNOWN" if "UNKNOWN" in values else "PASS"


def _rules(mapping):
    if type(mapping) is not dict:
        raise ValueError("Expected a concept map")
    result = {}
    for key, alternatives in mapping.items():
        if not _text(key) or type(alternatives) is not list or not alternatives:
            raise ValueError("Invalid concept or alternatives")
        phrases = set()
        for text in alternatives:
            if not _text(text) or len(parts := _clauses(text)) != 1:
                raise ValueError("Expected a single evidence clause")
            phrases.add(parts[0])
        result[key] = phrases
    return result


def _compile(plan):
    if type(plan) is not list or not 3 <= len(plan) <= 5:
        raise ValueError("Expected three to five planned turns")
    turns, owners, active, gap_aliases, phrases_seen = {}, {}, {}, {}, {}
    for turn in plan:
        if (
            type(turn) is not dict
            or not _text(turn.get("turn_id"))
            or turn["turn_id"] in turns
            or not _text(turn.get("question"))
        ):
            raise ValueError("Invalid or duplicate planned turn")
        rules = {d: _rules(turn.get(d, {})) for d in _DIMENSIONS}
        if not any(rules.values()):
            raise ValueError("Empty turn rubric")
        for concepts in rules.values():
            for key, alternatives in concepts.items():
                for phrase in alternatives:
                    if phrases_seen.setdefault(phrase, key) != key:
                        raise ValueError("Ambiguous evidence clause")
        for key, phrases in rules["corrections"].items():
            if key not in active or phrases & active[key]:
                raise ValueError("Correction requires a distinct prior claim")
            active[key] = phrases
        for dim in ("facts", "responsibilities", "gaps"):
            for key, phrases in rules[dim].items():
                if owners.setdefault(key, dim) != dim:
                    raise ValueError("Ambiguous concept")
                if dim == "gaps":
                    for phrase in phrases:
                        gap_aliases[phrase] = key
                elif active.setdefault(key, phrases) != phrases:
                    raise ValueError("Change a claim through corrections")
        rejected = _rules(turn.get("contradictions", {}))
        if not rejected.keys() <= active.keys() or any(
            phrases & active[key] for key, phrases in rejected.items()
        ):
            raise ValueError("Unknown rejected concept")
        turns[turn["turn_id"]] = (turn["question"], rules, rejected)
    return turns, owners, gap_aliases


def _speech(turn_id, channel, reference, row, verify, stats):
    transcript = row.get(channel)
    receipt = row.get(channel + "_receipt")
    if not (_text(reference) and _text(transcript) and receipt and verify is not None):
        return "UNKNOWN"
    if verify(turn_id, channel, reference, transcript, receipt) is not True:
        return "UNKNOWN"
    fidelity = score_fidelity_v3(reference, transcript)
    lexical = score_transcript(reference, transcript)
    if not fidelity["available"] or not lexical["available"]:
        return "UNKNOWN"
    stats["pairs"] += 1
    for key in ("reference_chars", "char_errors"):
        stats[key] += lexical[key]
    stats["number_unresolved"] += fidelity["number_unresolved"]
    for key in _CHANGES:
        stats[key] += int(fidelity[key] is True)
    if any(fidelity[key] for key in _CHANGES):
        return "FAIL"
    if fidelity["number_unresolved"] or lexical["char_errors"]:
        return "UNKNOWN"
    return "PASS"


def score_sequence(plan: list[dict], observations: list[dict], *, verify_audio=None) -> dict:
    """Grade in plan order. Per-turn evidence uses zero-based reply clause positions.

    Missing observations remain in all denominators. A known failure dominates a
    missing check. A dimension absent from the rubric is not scored.
    """
    turns, owners, gap_aliases = _compile(plan)
    rows = {}
    if type(observations) is not list:
        raise ValueError("Expected an observation list")
    for row in observations:
        if (
            type(row) is not dict
            or not _text(row.get("turn_id"))
            or row["turn_id"] not in turns
            or row["turn_id"] in rows
        ):
            raise ValueError("Unknown or duplicate observation")
        rows[row["turn_id"]] = row

    stats = {c: dict.fromkeys(_STATS, 0) for c in _CHANNELS}
    active, retired, asked = {}, {}, {}
    details = []
    for turn_id, (question, rules, rejected) in turns.items():
        row = rows.get(turn_id, {})
        reply = row.get("reply")
        clauses = _clauses(reply) if _text(reply) else []
        positions = {}
        for i, clause in enumerate(clauses):
            positions.setdefault(clause, []).append(i)
        for key, phrases in rules["corrections"].items():
            retired.setdefault(key, set()).update(active[key])
            retired[key] -= phrases
            active[key] = phrases
        for dim in ("facts", "responsibilities"):
            active.update(rules[dim])
        checks, evidence = {}, {}
        for dim, concepts in rules.items():
            if not concepts:
                continue
            hits = [positions.keys() & phrases for phrases in concepts.values()]
            evidence[dim] = sorted(i for group in hits for text in group for i in positions[text])
            checks[dim] = "PASS" if all(hits) else "UNKNOWN"
        for group, stale in ((rejected, False), (retired, True)):
            for key, phrases in group.items():
                if matches := positions.keys() & phrases:
                    dim = "corrections" if stale else owners[key]
                    checks[dim] = "FAIL"
                    evidence.setdefault("conflicts", []).extend(
                        sorted(i for text in matches for i in positions[text])
                    )
        repeats = []
        for i, clause in enumerate(clauses):
            if clause in gap_aliases:
                current = [len(details), i]
                first = asked.setdefault(gap_aliases[clause], current)
                if first != current:
                    repeats.append([first, current])
        if repeats:
            evidence["repeated_questions"] = repeats
            checks["non_repetition"] = "FAIL"
        elif rules["gaps"]:
            checks["non_repetition"] = checks["gaps"]
        known = set().union(*rules["gaps"].values(), *active.values())
        checks["coverage"] = "PASS" if clauses and positions.keys() <= known else "UNKNOWN"
        speech = {
            c: _speech(turn_id, c, ref, row, verify_audio, stats[c])
            for c, ref in (("asr", question), ("playback", reply))
        }
        details.append({"checks": checks, "evidence": evidence, **speech})
    return {
        "version": VERSION,
        **_grades(details),
        "turns": len(details),
        "turn_results": details,
        "speech": stats,
    }


def _grades(details):
    grades = {c: _grade([d[c] for d in details]) for c in _CHANNELS}
    grades["semantic"] = _grade([v for d in details for v in d["checks"].values()])
    return {"verdict": _grade(grades.values()), **grades}


def summarize(reports: list[dict]) -> dict:
    """Aggregate only fixed enum counts. Never copy identifiers or evidence excerpts."""
    if type(reports) is not list:
        raise ValueError("Expected a report list")
    grades = {key: dict.fromkeys(_STATES, 0) for key in ("verdict", "semantic", *_CHANNELS)}
    checks = {key: dict.fromkeys(_STATES, 0) for key in _CHECKS}
    stats = {c: dict.fromkeys(_STATS, 0) for c in _CHANNELS}
    turns = 0
    for report in reports:
        if type(report) is not dict or report.get("version") != VERSION:
            raise ValueError("Invalid sequence report")
        details = report.get("turn_results")
        if (
            type(details) is not list
            or not 3 <= len(details) <= 5
            or report.get("turns") != len(details)
        ):
            raise ValueError("Invalid sequence length")
        turns += len(details)
        for detail in details:
            if (
                type(detail) is not dict
                or type(detail.get("checks")) is not dict
                or "coverage" not in detail["checks"]
                or any(detail.get(c) not in _STATES for c in _CHANNELS)
            ):
                raise ValueError("Invalid turn evidence")
            for key, value in detail["checks"].items():
                if key not in checks or value not in _STATES:
                    raise ValueError("Invalid dimension grade")
                checks[key][value] += 1
        for key, grade in _grades(details).items():
            if report.get(key) != grade:
                raise ValueError("Inconsistent sequence grade")
            grades[key][grade] += 1
        for channel in _CHANNELS:
            speech = report.get("speech")
            if type(speech) is not dict or type(speech.get(channel)) is not dict:
                raise ValueError("Invalid speech evidence")
            for key in _STATS:
                count = speech[channel].get(key)
                if type(count) is not int or count < 0:
                    raise ValueError("Invalid speech count")
                stats[channel][key] += count
            pairs = speech[channel]["pairs"]
            if not sum(d[channel] != "UNKNOWN" for d in details) <= pairs <= len(details):
                raise ValueError("Inconsistent speech coverage")
    return {
        "version": VERSION,
        "sequences": len(reports),
        "turns": turns,
        **grades,
        "checks": checks,
        "speech": stats,
    }
