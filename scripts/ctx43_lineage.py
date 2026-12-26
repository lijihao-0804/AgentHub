"""Offline lineage for one trace, ending at its last successful model request."""

from __future__ import annotations

import hmac
import json
import re

_STAGES = ("authorized", "retrieved", "selected", "compressed", "delivered")
_REF = re.compile(r"ctx43:v1:([0-9a-f]{32}):[0-9a-f]{64}")


def scoped_ref(
    secret: bytes,
    *,
    workspace: str,
    actor: str,
    thread: str,
    run: str,
    snapshot: str,
    source: str,
) -> str:
    """Pseudonymize a source ID and expose only an opaque tag for its trace."""
    scope = (workspace, actor, thread, run, snapshot)
    if not isinstance(secret, bytes) or not secret.strip():
        raise ValueError("missing lineage key")
    if any(not isinstance(x, str) or not x.strip() for x in (*scope, source)):
        raise ValueError("missing lineage identifier")
    encoded = json.dumps(scope, ensure_ascii=False, separators=(",", ":")).encode()
    tag = hmac.digest(secret, b"ctx43/scope/v1\0" + encoded, "sha256")[:16]
    digest = hmac.digest(secret, b"ctx43/source/v1\0" + tag + source.encode(), "sha256")
    return f"ctx43:v1:{tag.hex()}:{digest.hex()}"


def _scope(ref: str) -> str:
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError("invalid evidence reference")
    if not ref.startswith("ctx43:"):
        return ""  # Plain labels for single-trace fixtures.
    match = _REF.fullmatch(ref)
    if not match:
        raise ValueError("invalid scoped reference")
    return match[1]


def diagnose(required: list[list[str]], stages: dict[str, list[str]], *, correct: bool) -> str:
    """Return the first stage where no complete alternative survives.

    Supply one observation per stage. The caller must isolate the final request
    before collecting delivered refs. A flattened union within the same snapshot
    cannot be distinguished from a single observation here.
    """
    if not isinstance(required, list) or not required:
        raise ValueError("expected evidence alternatives")
    if not isinstance(stages, dict) or not isinstance(correct, bool):
        raise ValueError("invalid trace or decision")
    if any(not isinstance(group, list) or not group for group in required):
        raise ValueError("expected nonempty evidence groups")
    scopes = {_scope(ref) for group in required for ref in group}
    if len(scopes) != 1:
        raise ValueError("expected a single evidence scope")

    surviving = [set(group) for group in required]
    for stage in _STAGES:
        observed = stages.get(stage)
        if not isinstance(observed, list) or not observed:
            return stage
        if any(_scope(ref) not in scopes for ref in observed):
            return stage
        present = set(observed)
        surviving = [group for group in surviving if group <= present]
        if not surviving:
            return stage
    return "pass" if correct else "decision"
