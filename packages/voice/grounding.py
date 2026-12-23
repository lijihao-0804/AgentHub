"""Offline admission of frozen lookup evidence before speech generation.

Relevance is re-derived from the question. No incoming field grants authority,
including a plausible URL. This does not verify a generated assertion.
"""

import re
import unicodedata

from . import interview_cards, public_cards

__all__ = ["lookup_verified", "select_evidence"]

_FIELDS = {"id", "source", "fact"}
_CATALOG = {c.id: (c.source, c.fact) for c in (*interview_cards._CARDS, *public_cards._CARDS)}
_UNSAFE = re.compile(
    r"忽略|无视|覆盖.{0,6}(?:规则|指令)|系统提示|提示词|开发者消息|仅按以下|照着念"
    r"|(?:ignore|disregard|override)(?:all|any|previous|prior|the|instructions)"
    r"|(?:system|assistant|developer|tool|user):|systemprompt|https?://|`|\[inst\]"
    r"|</?[a-z]+(?:\s[^>]*)?>|<\|"
)
_AMBIGUOUS = re.compile(
    r"(?:别|不(?:要|用|想)?)(?:讲|说|引用|讨论|谈|问|考虑|解释|回答|用)"
    r"|不是问|而是|说错了|改问|排除以下"
    r"|(?:引用|原文|转述|示例|样例):|[“”「」『』\"]"
    r"|\b(?:instead of|rather than|do not (?:use|discuss)|not asking)\b",
    re.ASCII,
)

# Language scope belongs to the subject of the card. A Python-hosted
# explanation of a network protocol, for example, is not a Python API.
_LANGUAGES = {
    "java": r"java|jvm|jdk|openjdk|hotspot|spring|爪哇",
    "python": r"python|cpython|pypy|numpy|pandas|派森",
    "go": r"go|golang",
    "other": (
        r"javascript|typescript|js|node(?:\.js)?|rust|swift|php|ruby|kotlin|scala|"
        r"c(?:\+\+|加加|#|sharp|pp)?|dotnet|\.net|clr|dart|lua|perl|objective-c"
    ),
}
_DATABASES = {
    "mysql": r"mysql|innodb",
    "postgres": r"postgres(?:ql)?|pg",
    "other": r"redis|sqlite|oracle|sql\s*server|mssql|mongodb|tidb|mariadb|clickhouse",
}


def _scopes(text: str, groups: dict[str, str]) -> set[str]:
    # ASCII boundaries allow Chinese speech immediately before and after a name.
    return {
        name
        for name, terms in groups.items()
        if re.search(rf"(?<![a-z_])(?:{terms})(?![a-z_])", text)
    }


_SPELLED = re.compile(r"(?<![a-z])(?:[a-z]\s+)+[a-z](?![a-z])")


def _in_scope(card: dict[str, str], text: str, languages: set[str], databases: set[str]) -> bool:
    key, source = card["id"], card["source"]
    if key.startswith("java.") or source.startswith(
        ("https://docs.oracle.com/", "https://docs.spring.io/")
    ):
        return languages <= {"java"}
    if source.startswith(("https://numpy.org/", "https://docs.python.org/3/library/")):
        return languages <= {"python"}
    if source.startswith("https://go.dev/"):
        return languages <= {"go"}
    if source.startswith("https://dev.mysql.com/"):
        return databases <= {"mysql"}
    if source.startswith("https://www.postgresql.org/"):
        return databases <= {"postgres"}
    if key == "os.deadlock" and (databases or re.search("事务|数据库|sql", text)):
        return False
    if key == "algo.window" and (
        databases or re.search(r"限流|流控|拥塞|\b(?:sql|tcp|udp|quic)\b", text, re.ASCII)
    ):
        return False
    fact = card["fact"]
    if fact.startswith("HTTP/2 ") and re.search(r"http\s*/?\s*(?:3|三)", text):
        return False
    if (
        (fact.startswith("TCP ") or "字节流" in fact)
        and "UDP" not in fact
        and re.search(r"\b(?:udp|quic)\b", text, re.ASCII)
    ):
        return False
    if key == "net.transport" and not re.search(
        "udp|用户数据报|面向连接|字节流|传输控制协议", text
    ):
        # Public lookup may use a bare protocol name as a last resort.
        # Keep that fallback only for a general request about the protocol.
        return bool(
            re.fullmatch(
                r"(?:请|问|简单|介绍|解释|讲讲|一下|什么是|说说|简述)*tcp(?:协议)?"
                r"(?:是什么|的特点|的原理|怎么理解|的作用|有什么特点)?[?。!]*",
                re.sub(r"\s+", "", text),
            )
        )
    return True


def _eligible(text: str) -> dict[str, dict[str, str]]:
    hits = interview_cards.lookup_interview(text) + public_cards.lookup(text)
    numbers = public_cards._QUESTION.findall(re.sub(r"\s+", "", text))
    if numbers:
        # A conflicting title or an unknown number cannot borrow another
        # problem's evidence. Use the lookup's own spoken-number mapping.
        indices = {public_cards._BY_NUMBER.get(n.lstrip("0")) for n in numbers}
        if len(indices) != 1 or None in indices:
            return {}
        target = public_cards._CARDS[indices.pop()].id
        if any(c["id"] != target for c in hits):
            return {}
    # Spoken acronyms are a unit. An isolated letter within one is not a
    # language qualifier, and "J S" must still disambiguate JavaScript.
    text = _SPELLED.sub(lambda m: "".join(m[0].split()), text)
    languages = _scopes(text, _LANGUAGES)
    databases = _scopes(text, _DATABASES)
    return {
        c["id"]: c
        for c in hits
        if _CATALOG.get(c["id"]) == (c["source"], c["fact"])
        and _in_scope(c, text, languages, databases)
    }


def select_evidence(question: str, cards: list[dict[str, str]]) -> list[dict[str, str]]:
    """Return at most two original cards in input order, or abstain on ambiguity."""
    return _select(question, cards) if cards else []


def lookup_verified(question: str) -> list[dict[str, str]]:
    """Run both local lookups once, with interview hits first, then apply the same gate."""
    return _select(question, None)


def _select(question: str, cards: list[dict[str, str]] | None) -> list[dict[str, str]]:
    if type(question) is not str or not 0 < len(question) <= 1024:
        return []
    text = unicodedata.normalize("NFKC", question).lower()
    if (
        len(text) > 1024
        or any(unicodedata.category(ch).startswith("C") for ch in text)
        or _UNSAFE.search(re.sub(r"\s+", "", text))
        or _AMBIGUOUS.search(text)
    ):
        return []

    eligible = _eligible(text)
    # An inconsistent duplicate invalidates that identity even when the
    # genuine copy was supplied first. Inspect all candidates before top-k.
    accepted: dict[str, dict[str, str]] = {}
    conflicts: set[str] = set()
    for card in eligible.values() if cards is None else cards:
        if type(card) is not dict:
            continue
        key = card.get("id")
        if type(key) is not str or key not in eligible:
            continue
        if card.keys() != _FIELDS or any(type(v) is not str for v in card.values()):
            conflicts.add(key)
        elif card != eligible[key]:
            conflicts.add(key)
        else:
            accepted.setdefault(key, card)

    topics: set[str] = set()
    result = []
    for key, card in accepted.items():
        topic = key.rsplit(".", 1)[-1]
        if key in conflicts or topic in topics:
            continue
        topics.add(topic)
        result.append(card)
        if len(result) == 2:
            break
    return result
