"""Independent service, learning and voice keys with bounded rotation overlap.

Set AGENTHUB_COACH_TOKEN, AGENTHUB_COACH_LEARNING_KEY and
AGENTHUB_VOICE_SOURCE_KEY independently. To roll a key, set its _PREVIOUS
and _PREVIOUS_UNTIL (UTC epoch seconds) together on the verifying service.
Senders use the new value. Remove both previous settings after the cutover.
There is no implicit fallback to a bearer when a signing key is missing.
"""

import hmac
import re
import time
from collections.abc import Mapping

BEARER = "AGENTHUB_COACH_TOKEN"
LEARNING = "AGENTHUB_COACH_LEARNING_KEY"
VOICE = "AGENTHUB_VOICE_SOURCE_KEY"
SECRET_NAMES = tuple(
    key + suffix for key in (BEARER, LEARNING, VOICE) for suffix in ("", "_PREVIOUS")
)


def keys(env: Mapping[str, str], name: str) -> tuple[str, ...]:
    """Invalid, missing or overlapping domains never authorize a request."""
    current = env.get(name, "")
    prior = env.get(name + "_PREVIOUS")
    until = env.get(name + "_PREVIOUS_UNTIL")
    if (prior is None) != (until is None):
        return ()
    candidates = (current,) if prior is None else (current, prior)
    for key in candidates:
        if (
            not 32 <= len(key) <= 4096
            or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", key)
            or sum(env.get(n) == key for n in SECRET_NAMES) != 1
        ):
            return ()
    if until is not None:
        if not re.fullmatch(r"[0-9]{1,12}", until):
            return ()
        if int(until) <= time.time():
            return (current,)
    return candidates


def matches(credential: str, candidates: tuple[str, ...]) -> bool:
    return credential.isascii() and any(
        [hmac.compare_digest(credential, key) for key in candidates]
    )


def signed(env: Mapping[str, str], name: str, message: bytes, signature: str) -> bool:
    macs = tuple(hmac.digest(key.encode(), message, "sha256").hex() for key in keys(env, name))
    return matches(signature, macs)
