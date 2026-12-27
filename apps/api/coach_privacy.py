"""Reject sensitive Coach input before reserving a turn or calling a provider."""

import os
import re
from collections.abc import Mapping

from apps.api.coach_input import _PAGE_REFERENCE, scan_variants
from apps.api.coach_keys import SECRET_NAMES
from packages.core.errors.exceptions import AgentHubError

# Adapt the value signatures from core.redaction and memory.admission. Their full
# policies also flag large integers or mere mentions of passwords in questions.
_CREDENTIAL = re.compile(
    r"""
    -----BEGIN[ \t]+(?:[A-Z0-9-]+[ \t]+)*PRIVATE[ \t]+KEY(?:[ \t]+BLOCK)?-----
    |(?<![a-z0-9])(?:
        sk-[a-z0-9_-]{12,}
        |(?:gh[pousr]_|github_pat_|glpat-|hf_|xox[baprs]-|sk_live_|rk_live_)[a-z0-9_-]{16,}
        |(?:AKIA|ASIA)[a-z0-9]{16}
        |AIza[a-z0-9_-]{35}
        |eyJ[a-z0-9_-]+\.[a-z0-9_-]+\.[a-z0-9_-]+
        |Bearer\s+[a-z0-9._~+/=-]{6,}
        |Authorization["']?\s*[:=]\s*["']?Basic\s+[a-z0-9+/=]{8,}
        |[a-z][a-z0-9+.-]{0,31}://[^\s/:@]*:[^\s/@]+@
        |(?:forge_session|leetcode_session|csrftoken)["']?\s*(?::|=(?!=))\s*["']?[^\s"';,]{3,}
    )
    """,
    re.IGNORECASE | re.VERBOSE | re.ASCII,
)

_ASSIGNMENT = re.compile(
    r"""
    (?:
        (?<![a-z0-9])(?:
            pass(?:word|wd|phrase|code)|pwd|secret
            |(?:api|private|secret|access|secret[ _-]?access)[ _-]?key
            |(?:client|app|api)[ _-]?secret
            |(?:access|refresh|session|auth|bearer|service|coach)[ _-]?token
            |authorization(?!["']?\s*[:=]\s*["']?(?:Bearer|Basic)\b)|cookie|sessionid
            |token(?=["'`]?\s*[:=]\s*(?:(?:str|string|bytes)\s*=\s*)?
                (?:["'`]|[a-z0-9_.~-]{0,64}[\d.~-]|[a-z]{20,}))
        )\b
        |密码|口令|密钥|秘钥|私钥|令牌
    )
    ["'`]?\s*(?::\s*(?:str|string|bytes)\s*=(?!=)|:=?|=(?!=)|是|\bis\b)\s*
    (?:
        "[^"\r\n]{4,}"|'[^'\r\n]{4,}'|`[^`\r\n]{4,}`
        |(?![a-z_][a-z0-9_.]*[\[(])[a-z0-9_!@#$%+./~=-]{6,}
    )
    """,
    re.IGNORECASE | re.VERBOSE | re.ASCII,
)


def _unsafe(value: object, secrets: tuple[str, ...], *, page: bool = False) -> bool:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if _unsafe(key, secrets, page=page):
                return True
            # Match the field name independently. A JSON value may contain
            # arbitrary quotes or newlines and must never act as a delimiter.
            if (
                isinstance(item, str)
                and item
                and isinstance(key, str)
                and any(
                    _ASSIGNMENT.fullmatch(f'{name.strip()}="value"') for name in scan_variants(key)
                )
            ):
                return True
            if _unsafe(
                item, secrets, page=page or key in {"page_context", "selected_state", "project"}
            ):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(_unsafe(item, secrets, page=page) for item in value)
    if not isinstance(value, str):
        return False
    return any(
        any(secret in text for secret in secrets)
        or _CREDENTIAL.search(text)
        or _ASSIGNMENT.search(text)
        or (page and _PAGE_REFERENCE.search(text))
        for text in scan_variants(value)
    )


def check_private_input(input_text: str, evidence: dict) -> None:
    """Check the validated JSON payload without modifying or logging its contents."""
    secrets = tuple(value for key in SECRET_NAMES if (value := os.getenv(key)))
    if _unsafe(input_text, secrets) or _unsafe(evidence, secrets):
        raise AgentHubError(
            "COACH_PRIVATE_INPUT", "Remove sensitive information before submitting.", 422
        )
