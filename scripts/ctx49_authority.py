"""One confirmation per exact operation. The host owns issuance and consumption.

Recheck before dispatch, after the reply, and under the effect transaction lock.
The host must consume or advance the live grant atomically with the effect.
Neither a model proposal nor the ability to compute a binding grants permission.
"""

import hmac
import re

from scripts.ctx43_panel import digest
from scripts.ctx43_trace import Scope

_EVENT = re.compile(r"e[1-9][0-9]*")


def _text(value):
    return type(value) is str and bool(value.strip()) and value.isprintable()


def bind(*, scope, target, operation, turn, question, revision, refs) -> str:
    """Bind the exact ordered evidence list and immutable request without logging it."""
    if (
        type(scope) is not Scope
        or type(scope.secret) is not bytes
        or not scope.secret.strip()
        or not all(
            map(
                _text,
                (
                    scope.workspace,
                    scope.actor,
                    scope.thread,
                    scope.run,
                    scope.snapshot,
                    target,
                    operation,
                    question,
                ),
            )
        )
        or type(turn) is not int
        or not 2 <= turn <= 7
        or type(revision) is not int
        or revision < 0
        or type(refs) is not list
        or not refs
        or any(type(ref) is not str or not _EVENT.fullmatch(ref) for ref in refs)
        or len(set(refs)) != len(refs)
    ):
        raise ValueError("Invalid confirmation binding")
    payload = [target, operation, turn, question, revision, refs]
    return scope.ref("ctx49:confirmation:v1:" + digest(payload))


def allowed(*, scope, target, operation, turn, question, revision, refs, read_grant) -> bool:
    """Read exactly one trusted (token, revision) snapshot for this check."""
    try:
        expected = bind(
            scope=scope,
            target=target,
            operation=operation,
            turn=turn,
            question=question,
            revision=revision,
            refs=refs,
        )
        evidence = tuple(refs)
        live = read_grant()
        if type(live) is not tuple or len(live) != 2:
            return False
        token, current = live
        return (
            type(current) is int
            and current == revision
            and type(token) is str
            and token.isascii()
            and hmac.compare_digest(token, expected)
            and all(type(item) is str for item in refs)
            and tuple(refs) == evidence
        )
    except Exception:
        # A failed authority read supplies no evidence. Never retry or expose its details.
        return False
