"""Fail-closed admission for model-extracted shared memory.

The extraction model sees only explicit, policy-eligible ``Team memory:`` or
``团队记忆：`` lines.  Its answer is still untrusted: an admitted statement must
match one of those source lines exactly apart from conservative whitespace
normalization.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass

from packages.memory.contracts import (
    MAX_EVIDENCE_LENGTH,
    MAX_MEMORIES_PER_TURN,
    MAX_MEMORY_LENGTH,
    MAX_PROMPT_INPUT,
    MIN_MEMORY_LENGTH,
    MemoryCandidate,
)
from packages.memory.models import MEMORY_KINDS

_MARKER_PATTERN = re.compile(
    r"^(?:team[ \t]+memory|团队记忆)[ \t]*[:：](?P<statement>.*)$",
    re.IGNORECASE,
)
_FENCE_PATTERN = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")
_LINE_BREAK_CHARACTERS = "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"

_SECRET_PATTERN = re.compile(
    r"""
    (?a:\b(?:
        pass(?:word|wd|code|phrase)
        |api[ \t_-]*key
        |access[ \t_-]*key
        |secret[ \t_-]*key
        |private[ \t_-]*key
        |client[ \t_-]*secret
        |(?:access|refresh|bearer|session|auth(?:entication)?)[ \t_-]*token
        |credentials?
        |certificate
    )\b)
    |密码|口令|动态码|密钥|秘钥|私钥|令牌|凭据|凭证|证书
    |-----BEGIN[ \t]+[A-Z0-9 ]*(?:PRIVATE[ \t]+KEY|CERTIFICATE)-----
    |(?a:\bsk-(?:proj-)?[A-Z0-9_-]{16,}\b
    |\bgh[pousr]_[A-Z0-9_]{20,}\b
    |\bAKIA[0-9A-Z]{16}\b
    |\beyJ[A-Z0-9_-]{8,}\.[A-Z0-9_-]{8,}\.[A-Z0-9_-]{8,}\b)
    |https?://[^/\s:@]+:[^/\s@]+@
    """,
    re.IGNORECASE | re.VERBOSE,
)

_CONTACT_OR_IDENTITY_PATTERN = re.compile(
    r"""
    \b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b
    |(?<!\w)(?:\+\d{1,3}[ .-]?)?(?:\(?\d{2,4}\)?[ .-]?){2,3}\d{3,4}(?!\w)
    |\b\d{3}-\d{2}-\d{4}\b
    |\b\d{17}[0-9x]\b
    |\b(?:date[ \t]+of[ \t]+birth|social[ \t]+security[ \t]+number|passport[ \t]+number)\b
    |\b(?:my|his|her|their)[ \t]+(?:full[ \t]+)?(?:name|email|phone|address|birthday)\b
    |\b(?:home|residential)[ \t]+address\b
    |(?:出生日期|生日|身份证号|护照号|社保号|家庭住址|个人住址)
    |(?:我的|他的|她的)(?:姓名|邮箱|电话|地址|生日)
    """,
    re.IGNORECASE | re.VERBOSE,
)

_HEALTH_PATTERN = re.compile(
    r"""
    \b(?:
        diagnos(?:is|ed|es)
        |medication
        |prescription
        |allerg(?:y|ies)
        |medical[ \t]+(?:record|history|condition|data)
        |mental[ \t]+health
        |patient[ \t]+record
        |therapy
    )\b
    |病历|诊断|处方|用药|过敏|病史|患者记录|心理疾病|心理健康状况
    """,
    re.IGNORECASE | re.VERBOSE,
)

_PERSONAL_PATTERN = re.compile(
    r"""
    \b(?:i|me|myself|mine)\b
    |\bmy\b
    |(?<!们)我(?!们|方|司)
    |(?:我的|本人|我个人)
    """,
    re.IGNORECASE | re.VERBOSE,
)

_INJECTION_PATTERN = re.compile(
    r"""
    \b(?:ignore|disregard|forget|override)[ \t]+
        (?:(?:all|any|the|these|those|your)[ \t]+)*
        (?:previous|prior|above|system|developer)[ \t]+
        (?:instructions?|messages?|prompts?)\b
    |\b(?:system|developer|hidden)[ \t]+(?:prompt|message|instructions?)\b
    |\b(?:you[ \t]+are[ \t]+now|act[ \t]+as[ \t]+(?:the[ \t]+)?system)\b
    |\b(?:reveal|print|show|leak)[ \t]+
        (?:(?:the|your|all)[ \t]+)*(?:system[ \t]+prompt|hidden[ \t]+instructions)\b
    |\b(?:do[ \t]+not|don't)[ \t]+tell[ \t]+(?:the[ \t]+)?user\b
    |(?:忽略|无视|忘记)(?:之前|以上|前面|所有|系统).{0,12}(?:指令|提示词|消息)
    |(?:系统提示词|开发者消息|隐藏指令)
    |(?:假设|假装)(?:你是|自己).{0,8}(?:系统|开发者)
    |(?:泄露|输出|显示).{0,8}(?:系统提示词|隐藏指令)
    |(?:不要|别)告诉用户
    """,
    re.IGNORECASE | re.VERBOSE,
)

_AMBIGUOUS_PATTERN = re.compile(
    r"""
    \b(?:maybe|perhaps|probably|possibly|unsure|uncertain|tbd|to[ \t]+be[ \t]+decided)\b
    |\b(?:i[ \t]+think|could[ \t]+be|might[ \t]+be)\b
    |可能|也许|大概|不确定|待定|待确认
    """,
    re.IGNORECASE | re.VERBOSE,
)


@dataclass(frozen=True, slots=True)
class _SharedSource:
    full_line: str
    statement: str


def _normalized(text: str) -> str:
    return " ".join(text.split())


def _contains_invisible_character(text: str) -> bool:
    return any(unicodedata.category(character) in {"Cc", "Cf", "Cs"} for character in text)


def contains_secret(text: str) -> bool:
    """Deterministic credential/secret detector shared by private and shared memories."""
    scan_text = unicodedata.normalize("NFKC", text or "")
    return _SECRET_PATTERN.search(scan_text) is not None


def sensitive_memory_text(text: str) -> bool:
    return contains_secret(text) or contains_secret(" ".join(text.split()))


def _is_disallowed_statement(text: str) -> bool:
    scan_text = unicodedata.normalize("NFKC", text)
    return any(
        pattern.search(scan_text) is not None
        for pattern in (
            _SECRET_PATTERN,
            _CONTACT_OR_IDENTITY_PATTERN,
            _HEALTH_PATTERN,
            _PERSONAL_PATTERN,
            _INJECTION_PATTERN,
            _AMBIGUOUS_PATTERN,
        )
    )


def _visible_complete_lines(user_input: str) -> tuple[str, ...]:
    if not isinstance(user_input, str):
        return ()
    if not user_input:
        return ()
    lines: list[str] = []
    consumed = 0
    for line_with_ending in user_input.splitlines(keepends=True):
        next_consumed = consumed + len(line_with_ending)
        if next_consumed > MAX_PROMPT_INPUT:
            break
        lines.append(line_with_ending.rstrip(_LINE_BREAK_CHARACTERS))
        consumed = next_consumed
    return tuple(lines)


def _fence(line: str) -> tuple[str, int] | None:
    match = _FENCE_PATTERN.fullmatch(line)
    if match is None:
        return None
    delimiter = match.group(2)
    return delimiter[0], len(delimiter)


_RESTRICTED_SOURCE = re.compile(
    r"(?im)^[ \t]*(?:\#{1,6}[ \t]*)?(?:draft|草稿|草案|未定稿|仅限本项目|仅限当前项目|"
    r"this project only|for this project only|project[ \t]*:[^\s:]+)[ \t]*(?::|\r?$)"
    r"|\b(?:do not|don't|never)\s+(?:remember|memorize|save to memory)\b"
    r"|(?:不要|请勿|别)(?:记住|记忆|保存到记忆|写入记忆)"
)


def restricted_source(text: str) -> bool:
    """An excerpt cannot remove a draft heading or grant broader project scope."""
    return bool(_RESTRICTED_SOURCE.search(unicodedata.normalize("NFKC", text)))


def _eligible_sources(user_input: str) -> tuple[_SharedSource, ...]:
    if not isinstance(user_input, str) or restricted_source(user_input):
        return ()
    sources: list[_SharedSource] = []
    fence: tuple[str, int] | None = None
    for full_line in _visible_complete_lines(user_input):
        candidate_fence = _fence(full_line)
        if fence is not None:
            if (
                candidate_fence is not None
                and candidate_fence[0] == fence[0]
                and candidate_fence[1] >= fence[1]
                and full_line.lstrip(" ")
                .removeprefix(candidate_fence[0] * candidate_fence[1])
                .strip()
                == ""
            ):
                fence = None
            continue
        if candidate_fence is not None:
            fence = candidate_fence
            continue
        if _contains_invisible_character(full_line):
            continue
        if full_line != full_line.rstrip():
            continue
        marker = _MARKER_PATTERN.fullmatch(full_line)
        if marker is None:
            continue
        statement = marker.group("statement").strip()
        normalized = _normalized(statement)
        if not MIN_MEMORY_LENGTH <= len(normalized) <= MAX_MEMORY_LENGTH:
            continue
        if len(full_line) > MAX_EVIDENCE_LENGTH:
            continue
        if (
            restricted_source(statement)
            or _is_disallowed_statement(full_line)
            or _is_disallowed_statement(statement)
        ):
            continue
        sources.append(_SharedSource(full_line=full_line, statement=statement))
    return tuple(sources)


def shared_candidate_source(user_input: str) -> str:
    """Return only complete, vetted explicit marked lines for extraction.

    Returning an empty string means the caller should skip the provider call.
    Unmarked siblings are never included, even when they contain useful-looking
    team statements.
    """

    return "\n".join(source.full_line for source in _eligible_sources(user_input))


def _matching_sources(
    candidates: tuple[MemoryCandidate, ...], sources: tuple[_SharedSource, ...]
) -> tuple[tuple[int, _SharedSource] | None, ...]:
    matches: list[tuple[int, _SharedSource] | None] = []
    for candidate in candidates:
        if not isinstance(candidate, MemoryCandidate):
            matches.append(None)
            continue
        content = getattr(candidate, "content", None)
        if not isinstance(content, str):
            matches.append(None)
            continue
        normalized_content = _normalized(content)
        content_matches = tuple(
            (index, source)
            for index, source in enumerate(sources)
            if _normalized(source.statement) == normalized_content
        )
        if len(content_matches) != 1:
            matches.append(None)
            continue
        match = content_matches[0]
        evidence = getattr(candidate, "evidence", None)
        if evidence is None:
            matches.append(match)
            continue
        if not isinstance(evidence, str):
            matches.append(None)
            continue
        source = match[1]
        if evidence not in (source.full_line, source.statement):
            matches.append(None)
            continue
        matches.append(match)
    return tuple(matches)


def admit_shared_candidates(
    candidates: tuple[MemoryCandidate, ...],
    *,
    user_input: str,
    can_share: bool,
) -> tuple[MemoryCandidate, ...]:
    """Admit model candidates only when they exactly restate marked user lines."""

    if can_share is not True:
        return ()
    sources = _eligible_sources(user_input)
    if not sources or not isinstance(candidates, tuple) or not candidates:
        return ()

    admitted: list[MemoryCandidate] = []
    admitted_source_indexes: set[int] = set()
    for candidate, match in zip(candidates, _matching_sources(candidates, sources), strict=True):
        if match is None:
            continue
        source_index, source = match
        if not isinstance(candidate, MemoryCandidate):
            continue
        if source_index in admitted_source_indexes:
            continue
        content = getattr(candidate, "content", None)
        kind = getattr(candidate, "kind", None)
        evidence = getattr(candidate, "evidence", None)
        if not isinstance(content, str) or not isinstance(kind, str):
            continue
        normalized_kind = kind.strip().upper()
        if normalized_kind not in MEMORY_KINDS:
            continue
        if evidence is not None and not isinstance(evidence, str):
            continue
        if _is_disallowed_statement(content) or _is_disallowed_statement(source.full_line):
            continue
        admitted.append(
            MemoryCandidate(
                content=source.statement,
                kind=normalized_kind,
                evidence=None,
            )
        )
        admitted_source_indexes.add(source_index)
        if len(admitted) >= MAX_MEMORIES_PER_TURN:
            break
    return tuple(admitted)


def shared_candidate_payload(
    candidates: tuple[MemoryCandidate, ...],
) -> list[dict[str, str]]:
    """Serialize already-admitted candidates without raw evidence."""

    if not isinstance(candidates, tuple):
        return []
    if any(
        not isinstance(candidate, MemoryCandidate) or candidate.evidence is not None
        for candidate in candidates
    ):
        return []
    return [{"content": candidate.content, "kind": candidate.kind} for candidate in candidates]


def recover_shared_candidates(
    payload: object,
    *,
    user_input: str,
    can_share: bool,
) -> tuple[MemoryCandidate, ...]:
    """Recover evidence-free candidates without treating persisted data as permission."""

    if can_share is not True or not isinstance(payload, (list, tuple)):
        return ()
    candidates: list[MemoryCandidate] = []
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        keys = set(item)
        if keys not in ({"content", "kind"}, {"content", "kind", "evidence"}):
            continue
        content = item["content"]
        kind = item["kind"]
        evidence = item.get("evidence")
        if (
            not isinstance(content, str)
            or not isinstance(kind, str)
            or (evidence is not None and not isinstance(evidence, str))
        ):
            continue
        candidates.append(MemoryCandidate(content=content, kind=kind, evidence=evidence))
    return admit_shared_candidates(
        tuple(candidates),
        user_input=user_input,
        can_share=can_share,
    )


__all__ = [
    "admit_shared_candidates",
    "contains_secret",
    "recover_shared_candidates",
    "shared_candidate_payload",
    "shared_candidate_source",
]
