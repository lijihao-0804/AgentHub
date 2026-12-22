"""One-shot, operator-owned interactive Coach holdout. No live data or embedded grader.

The site adapter passed to groups/project is from the exact candidate site build.
Neither the answer key nor any review assignment is part of a model request.
"""

import re
from pathlib import Path
from uuid import UUID

from apps.api.coach_input import CoachTurn
from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.evaluation.blind_review import Case, Plan
from scripts.coach_holdout import _consume
from scripts.coach_probe import _require

VERSION = "coach-interactive-functional-v1"
_HEADER = re.compile(r"\[\[\s*(ui|view)\s*:", re.I)


def _validate(rows):
    _require(type(rows) is list and 1 <= len(rows) <= 50)
    for row in rows:
        _require(type(row) is dict and set(row) == {"id", "family", "body", "rubric"})
        for k in ("id", "family"):
            _require(type(row[k]) is str and row[k].strip() == row[k] and row[k])
        _require(type(row["rubric"]) is dict and row["rubric"])
        body = row["body"]
        _require(type(body) is dict and body.keys() <= {"input_text", "presentation", "study_mode"})
        turn = CoachTurn.model_validate(dict(body, client_token="1" * 32))
        _require(turn.presentation == "interactive-v1" and turn.study_mode == "auto")
    _require(len({r["id"] for r in rows}) == len(rows))
    _require(len({canonical_json_hash(r["body"]["input_text"]) for r in rows}) == len(rows))


def expose(root: Path, digests: dict[str, str], candidate: dict) -> list[dict]:
    """The ledger is shared with the old format. Renaming cannot renew a seal."""
    samples = _consume(root, digests, candidate, VERSION)
    _validate(samples)
    return samples


def groups(samples, offer):
    """Negotiate the public no-page route as the site does, then strip all labels."""
    _validate(samples)
    requests = []
    for row in samples:
        body = row["body"].copy()
        capabilities = offer(body["input_text"], None, "auto", None, personal=False)
        if capabilities is None:
            body.pop("presentation")
        else:
            _require(capabilities["presentation"] == "interactive-v1")
        requests.append([body])
    return requests


def collect(samples, events, *, offer, project):
    """Require exactly one attempt and revocation per independent prompt.

    Missing/failed generations stay in the denominator. Reject inconsistent or
    duplicate records instead of giving the best completion another chance.
    """
    _validate(samples)
    results = []
    source = iter(events)
    for i, row in enumerate(samples):
        _require(canonical_json(next(source, None)) == canonical_json({"attempt": i}))
        outcome = next(source, None)
        _require(type(outcome) is dict)
        _require(canonical_json(next(source, None)) == canonical_json({"revoked": i}))
        if canonical_json(outcome) == canonical_json({"failed": i}):
            results.append({"answer": "", "view": None, "errors": ["generation"]})
            continue
        _require(type(outcome.get("index")) is int and outcome["index"] == i)
        answer = outcome["answer"]
        _require(type(answer) is str)
        approved = offer(row["body"]["input_text"], None, "auto", None, personal=False)
        raw = outcome.get("interactive_view")
        run = {"status": "SUCCEEDED", "final_output": answer, "interactive_view": raw}
        view = project(run, approved).get("interactive_view")
        errors = []
        if not answer.strip() or _HEADER.search(answer):
            errors.append("body")
        if canonical_json(view) != canonical_json(raw):
            errors.append("projection")
        if outcome.get("line") is not None or outcome.get("view") is not None:
            errors.append("unexpected_decoration")
        results.append({"answer": answer, "view": view, "errors": errors})
    end = object()
    _require(next(source, end) is end)
    return results


def blind_plan(
    samples, results, *, submitter: UUID, reviewers: tuple[UUID, UUID], adjudicator: UUID
):
    """Hide route, model, score, case name and family from voters."""
    _validate(samples)
    return Plan(
        submitter=submitter,
        reviewers=reviewers,
        adjudicator=adjudicator,
        cases=tuple(
            Case(
                key=s["id"],
                family=s["family"],
                prompt=s["body"]["input_text"],
                evidence=canonical_json(s["rubric"]),
                answer=canonical_json({"answer": r["answer"], "view": r["view"]}),
            )
            for s, r in zip(samples, results, strict=True)
        ),
    )
