"""Credential-free, offline inspection of the post-signature project projection."""

import json
import os
import sys
from pathlib import Path

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if __name__ == "__main__":
    os.environ.pop("AGENTHUB_COACH_TOKEN", None)

from apps.api.coach_learning import LearningFacts
from apps.api.coach_privacy import check_private_input
from packages.core.errors.exceptions import AgentHubError
from packages.core.project_material import (
    PROJECT_REQUEST,
    parse_material,
    select_evidence,
    selection_data,
    selection_task,
)
from packages.core.repository_evidence import CompletionProbe, RepositoryProbe, TestQuestion


def inspect_material(material: str) -> dict:
    """Only disclose validated labels and a fixed category, never the supplied text."""
    try:
        facts = LearningFacts.model_validate({"project": {"material": material}})
        check_private_input(
            PROJECT_REQUEST, {"learning_facts": facts.model_dump(exclude_none=True)}
        )
        evidence = select_evidence(parse_material(material))
        check = evidence.check
        selection_data(evidence)
        selection_task(evidence)
        evidence.question()
    except (AgentHubError, ValueError, TypeError):
        return {"admitted": False, "sources": [], "fallback": "invalid"}
    if isinstance(check, TestQuestion):
        category = "assertion"
    elif isinstance(check, CompletionProbe):
        category = "outcome"
    elif isinstance(check, RepositoryProbe):
        category = "clarify" if check.change == "分工还不明确" else "repository"
    elif check:
        category = "verification"
    else:
        category = "pair" if evidence.related else "focus"
    return {
        "admitted": True,
        "sources": [s.label for s in evidence.sources],
        "fallback": category,
    }


def main() -> int:
    if sys.argv[1:] not in ([], ["--lines"]):
        return 2
    # The checker cannot authenticate a request. It needs neither live secrets
    # nor a database and must not accidentally test for a local token value.
    stream = sys.stdin.buffer
    batch = bool(sys.argv[1:])
    while True:
        raw = stream.readline(16_385) if batch else stream.read(16_385)
        if batch and not raw:
            break
        if len(raw) > 16_384:
            while batch and raw and not raw.endswith(b"\n"):
                raw = stream.readline(16_385)
            raw = b""
        try:
            material = raw.removesuffix(b"\r\n").removesuffix(b"\n").decode("utf-8-sig")
            result = inspect_material(material)
        except Exception:
            result = {"admitted": False, "sources": [], "fallback": "invalid"}
        print(json.dumps(result, separators=(",", ":")), flush=True)
        if not batch:
            break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
