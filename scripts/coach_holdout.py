"""Operator-side synthetic holdout controls. Not a published DatasetVersion or Experiment.

Keep the ledger and packets private. The caller freezes the candidate before opening the
suite and transmits only groups of unlabelled inputs to the isolated inference process.
"""

import hashlib
import os
import re
from datetime import UTC, datetime
from itertools import groupby
from pathlib import Path
from uuid import uuid4

from apps.api.coach_input import CoachTurn
from packages.agent_templates.teaching import PROBLEM_BY_KIND, public_example
from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from scripts.coach_probe import (
    _ROOT,
    _decode,
    _id,
    _match_stream,
    _receipt,
    _require,
    _validate_run,
)

VERSION = "coach-functional-holdout-v1"
_FIELDS = {"id", "session", "family", "body", "expected_view", "expected_line", "rubric"}
_INPUT = {
    "input_text",
    "page_context",
    "practice_snapshot",
    "study_mode",
    "teaching_step",
    "presentation",
}


def _unique(rows):
    return len(rows) == len(set(rows))


def _validate(samples):
    _require(type(samples) is list and 0 < len(samples) <= 50)
    for row in samples:
        _require(type(row) is dict and row.keys() == _FIELDS)
        for key in ("id", "session", "family", "rubric"):
            _require(type(row[key]) is str and row[key].strip())
        body = row["body"]
        _require(type(body) is dict and body.keys() <= _INPUT)
        turn = CoachTurn.model_validate(dict(body, client_token="a" * 32))
        kind, line = row["expected_view"], row["expected_line"]
        if kind is not None:
            _require(turn.presentation == "teaching-v1" and kind in PROBLEM_BY_KIND)
        if line is not None:
            _require(turn.presentation == "code-v1" and type(line) is int)
            source = (turn.practice_snapshot or "").splitlines()
            _require(1 <= line <= len(source) and source[line - 1].strip())
    _require(_unique([r["id"] for r in samples]))
    _require(_unique([canonical_json_hash(r["body"]) for r in samples]))
    seen = set()
    for name, group in groupby(samples, key=lambda r: r["session"]):
        _require(name not in seen and len({r["family"] for r in group}) == 1)
        seen.add(name)


def expose(root: Path, digests: dict[str, str], candidate: dict) -> list[dict]:
    """Record access before reading. A torn write, parse error or crash consumes the seal.

    One ledger per source digest, independent of build, path, order and scoring plan.
    Never use mutable development data or put a ledger in a disposable checkout.
    """
    samples = _consume(root, digests, candidate, VERSION)
    _validate(samples)
    return samples


def _consume(root: Path, digests: dict[str, str], candidate: dict, schema: str) -> list[dict]:
    _require(bool(digests) and _unique(list(digests.values())))
    for name, digest in digests.items():
        _require(re.fullmatch(r"[a-z0-9_]+", name) and re.fullmatch("[a-f0-9]{64}", digest))
    for field in ("build", "site_build"):
        _require(re.fullmatch("[a-f0-9]{40}", candidate[field]))
    _id(candidate["version"])
    for field in ("spec", "plan"):
        _require(re.fullmatch("[a-f0-9]{64}", candidate[field]))
    event = canonical_json(
        dict(
            at=datetime.now(UTC).isoformat(),
            schema=schema,
            files=digests,
            candidate=candidate,
            split="independent-functional",
            exposure=1,
        )
    ).encode()
    ledger = root / "exposures"
    ledger.mkdir(mode=0o700, exist_ok=True)
    for digest in sorted(digests.values()):
        fd = os.open(ledger / (digest + ".json"), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(event)
            stream.flush()
            os.fsync(stream.fileno())
    samples = []
    for name, digest in digests.items():
        data = (root / "sealed" / (name + ".json")).read_bytes()
        _require(hashlib.sha256(data).hexdigest() == digest)
        rows = _decode(data)
        _require(type(rows) is list)
        samples.extend(rows)
    return samples


def inputs(samples: list[dict]) -> list[list[dict]]:
    """Never include a key, family, expected label or rubric in the inference channel."""
    _validate(samples)
    return [[s["body"] for s in group] for _, group in groupby(samples, key=lambda r: r["session"])]


def projection_matches(sample, result):
    """Strict optional decoration fidelity only. Text needs independent review."""
    if result and result.get("interactive_view") is not None:
        # The legacy grader cannot score a generated card or a no-card veto.
        return False
    if not result or not result.get("answer", "").strip() or "[[view:" in result["answer"]:
        return False
    view, line = result["view"], result["line"]
    kind = sample["expected_view"]
    expected = None if kind is None else public_example(kind).model_dump(mode="json")
    if canonical_json(view) != canonical_json(expected):
        return False
    target = sample["expected_line"]
    if target is None:
        return line is None
    return (
        type(line) is dict
        and line.keys() == {"v", "category", "line"}
        and type(line["v"]) is int
        and line["v"] == 1
        and type(line["line"]) is int
        and line["line"] == target
        and line["category"] in ("boundary", "logic", "implementation", "complexity", "syntax")
    )


def infer(client, version, groups, emit):
    """Loopback only. No retries, no resuming an interrupted session, no public stdout.

    emit is a private operator sink. Index each result by the original ordinal.
    A failed turn skips its dependent follow-ups. Failed revocation aborts the run.
    """
    seen = {_id(version)}
    _require(type(groups) is list and all(type(g) is list and g for g in groups))
    _require(0 < sum(map(len, groups)) <= 50)
    for group in groups:
        for body in group:
            _require(type(body) is dict and body.keys() <= _INPUT)
            CoachTurn.model_validate(dict(body, client_token="a" * 32))
    start = 0
    for group in groups:
        conversation, subject = str(uuid4()), str(uuid4())
        path = _ROOT + conversation
        headers = {"X-Coach-Subject": subject}
        try:
            opened = client.put(path, headers=headers)
            _require(opened.status_code == 200)
            binding = _decode(opened.content)
            _require(binding["conversation_id"] == conversation)
            thread = _id(binding["thread_id"])
            for value in (subject, conversation, thread):
                _require(value not in seen)
                seen.add(value)
            for offset, body in enumerate(group):
                token = {"client_token": uuid4().hex}
                index = start + offset
                emit({"attempt": index})
                try:
                    response = client.post(
                        path + "/turns/stream", json=body | token, headers=headers
                    )
                    run, turn, evidence = _receipt(response, api=True)
                    _require(seen.isdisjoint((run, turn)))
                    seen.update((run, turn))
                    resolved = client.post(path + "/turns/resolve", json=token, headers=headers)
                    _require(
                        resolved.status_code == 200
                        and _decode(resolved.content)
                        == dict(thread_id=thread, run_id=run, turn_id=turn)
                    )
                    reply = client.get(path + "/runs/" + run, headers=headers)
                    _require(reply.status_code == 200)
                    result = _decode(reply.content)
                    _validate_run(result, run, thread)
                    _require(result["agent_version_id"] == version)
                    _match_stream(evidence, result)
                except Exception:
                    emit({"failed": index})
                    break
                emit(
                    dict(
                        index=index,
                        run=run,
                        thread=thread,
                        answer=result["final_output"],
                        view=result.get("teaching_view"),
                        **(
                            {"interactive_view": result["interactive_view"]}
                            if "interactive_view" in result
                            else {}
                        ),
                        line=result.get("code_annotation"),
                        input_tokens=result["total_input_tokens"],
                        output_tokens=result["total_output_tokens"],
                    )
                )
        finally:
            _require(client.delete(path, headers=headers).status_code == 204)
            emit({"revoked": start})
        start += len(group)
