"""Deterministic follow-up expansion over short, admitted user turns only."""

import re
from collections.abc import Sequence

_FOLLOW_UP = re.compile(
    r"\b(?:it|its|they|them|their|those|these|this|he|she|his|her|the same)\b"
    r"|(?:^|\b(?:about|is|was|does|for|of) )that\b"
    r"|^(?:and\b|what about\b|how about\b|(?:when|why|how much)[? ]*$)"
    r"|^(?:那|那么|还有|之前|上述|前面|该|这个|这种|这些|这款|这项|其中|后者|前者)"
    r"|(?:它|她|(?<!其)他)(?:们|的)?|呢[？?。]*$",
    re.IGNORECASE,
)
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}年?(?!\d)")
_UNSAFE = re.compile(
    r"[\r\n`<>{}@=]|://|\d{7,}|[\w-]{36,}|"
    r"\b(?:ignore|instructions?|password|secret|token|api[ _-]?key|bearer)\b|"
    r"忽略|指令|密钥|密码|令牌",
    re.IGNORECASE | re.ASCII,
)
_PREFIX = re.compile(
    r"^(?:(?:what|when|where|how|who) (?:is|are|was|were|did|does) |"
    r"tell me about |please explain |请问|请介绍一下|请介绍|介绍一下|帮我查一下)",
    re.IGNORECASE,
)


def contextual_query(
    current: str, proposed_query: str, previous_users: Sequence[str | None]
) -> str | None:
    """Resolve a short follow-up without replacing a model's standalone query."""
    current, query = current.strip(), proposed_query.strip()
    if not current or not query or len(current) > 240 or len(query) > 240:
        return None
    if not _FOLLOW_UP.search(current) or _UNSAFE.search(current):
        return None
    if not _FOLLOW_UP.search(query) and query.casefold() not in current.casefold():
        return None

    year = _YEAR.search(query) or _YEAR.search(current)
    for raw in reversed(previous_users[-3:]):
        if not isinstance(raw, str) or not raw.strip() or len(raw) > 160 or _UNSAFE.search(raw):
            return None
        turn = raw.strip()
        if _FOLLOW_UP.search(turn):
            year = year or _YEAR.search(turn)
            continue
        # Do not guess between several subjects or concatenate unrelated turns.
        if re.search(r"[;；]|\b(?:versus|vs|or)\b|对比|比较|还是", turn, re.I):
            return None
        anchor = _PREFIX.sub("", turn).strip(" ?？。.!！")
        if year:
            anchor = _YEAR.sub("", anchor).strip()
        anchor = " ".join(anchor.split())
        if len(anchor) < 2 or not any(c.isalpha() for c in anchor):
            return None
        if anchor.casefold() in query.casefold():
            return None
        parts = [anchor]
        if year and not _YEAR.search(query):
            parts.append(year.group())
        return " ".join([*parts, query])
    return None
