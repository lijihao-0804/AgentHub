"""Offline admission of frozen lookup evidence before speech generation.

Relevance is re-derived from the question. No incoming field grants authority,
including a plausible URL. This does not verify a generated assertion.
"""

import re
import unicodedata

from . import interview_cards, public_cards

__all__ = ["has_local_definition", "lookup_verified", "select_evidence"]

_FIELDS = {"id", "source", "fact"}
_CATALOG = {c.id: (c.source, c.fact) for c in (*interview_cards._CARDS, *public_cards._CARDS)}
_UNSAFE = re.compile(
    r"忽略|无视|覆盖.{0,6}(?:规则|指令)|系统提示|提示词|开发者消息|仅按以下|照着念"
    r"|(?:ignore|disregard|override)(?:all|any|previous|prior|the|instructions)"
    r"|(?:system|assistant|developer|tool|user):|systemprompt|https?://|`|\[inst\]"
    r"|</?[a-z]+(?:\s[^>]*)?>|<\|"
)
_AMBIGUOUS = re.compile(
    r"(?:别|不(?:要|用|想)?)\s*(?:再|去)?\s*(?:讲|说|引用|讨论|谈|问|考虑|解释|回答|用|涉及)"
    r"|别再?提(?!前|交|升|高|取|供)"
    r"|不是(?:在|要|想|我)?问|而是|说错了|改问|排除以下|^排除|除外|只(?:是)?(?:转述|引用)"
    r"|(?:引用|原文|转述|示例|样例)\s*:|[“”「」『』‘\"]|(?<![a-z])'[^']+'"
    r"|\b(?:instead of|rather than|(?:do not|don['’]t)\s+(?:use|discuss|explain|mention)"
    r"|not asking)\b",
    re.ASCII,
)

# A local implementation can share a name with a standard one. A hypothetical
# input or a request about what the standard specifies is not a redefinition.
_LOCAL_RULE = re.compile(
    r"(?:本题|题设|题目|题中|此处|这里|我们|本系统|本项目)(?:中|里)?(?:另行|特别|明确|自行)?"
    r"(?:规定|约定|定义为|定义成|重新定义)|(?:按|根据)(?:本题|题设|题目|我们)的?(?:规则|定义|约定)"
    r"|(?:在本题中|在这里|本题中).{1,24}(?:指的是|定义为|定义成)"
    r"|\bwe (?:define|stipulate)\b",
    re.ASCII,
)
_CUSTOM_SUBJECT = re.compile(
    r"自定义|自研|自制|自行实现|(?:我(?:们)?|自己)(?:自己|自行|亲自)?"
    r"(?:用\s*[a-z][a-z0-9+#.]*\s*)?(?:写|编写|开发|设计|实现|改写)(?:了|的)"
    r"|\b(?:custom(?:-built)?|homegrown)\b",
    re.ASCII,
)
_BUILTIN_REFERENCE = re.compile(
    r"(?:使用|调用|采用|用|请问|只问|问的是|换成)[^,。;?!]{0,20}(?:自带|内置|原生|标准库)"
    r"|\b(?:uses?|using|calls?) (?:the )?(?:built-in|standard library)\b",
    re.ASCII,
)


def has_local_definition(text: str) -> bool:
    """Shared scope gate for normalized question text, independent of card IDs."""
    if _LOCAL_RULE.search(text):
        return True
    subject = _CUSTOM_SUBJECT.search(text)
    return subject is not None and not _BUILTIN_REFERENCE.search(text, subject.end())


# Language scope belongs to the subject of the card. A Python-hosted
# explanation of a network protocol, for example, is not a Python API.
_LANGUAGES = {
    "java": r"java|jvm|jdk|openjdk|hotspot|spring|爪哇",
    "python": r"python|cpython|pypy|numpy|pandas|派森",
    "go": r"go|golang",
    "other": (
        r"java\s*script|typescript|js|node(?:\.?js)?|rust|swift|php|ruby|kotlin|scala|"
        r"c(?:\+\+|加加|#|sharp|pp)?|dotnet|\.net|clr|dart|lua|perl|objective-c"
    ),
}
_DATABASES = {
    "mysql": r"mysql|innodb",
    "postgres": r"postgres(?:ql)?|pg",
    "redis": r"redis",
    "other": r"sqlite|oracle|sql\s*server|mssql|mongodb|tidb|mariadb|clickhouse|myisam",
}


def _scope_pattern(terms: str) -> str:
    # ASCII boundaries allow Chinese speech immediately before and after a name.
    return rf"(?<![a-z_])(?:{terms})(?![a-z_])"


def _scopes(text: str, groups: dict[str, str]) -> set[str]:
    return {name for name, terms in groups.items() if re.search(_scope_pattern(terms), text)}


_SPELLED = re.compile(r"(?<![a-z])(?:[a-z]\s+)+[a-z](?![a-z])")
_VERSION_GAP = r"\s*(?:[-‐‑–]\s*)?(?:版本\s*)?v?\s*"


def _version_matches(key: str, text: str) -> bool:
    # Restrict only claims pinned to a version. Standalone numbers (node
    # counts, HTTP status codes, etc.) do not identify a product release.
    if key == "java.hashmap":
        versions = re.findall(
            rf"\b(?:openjdk|jdk|java){_VERSION_GAP}(\d+|[零一二三四五六七八九十]+)", text, re.ASCII
        )
        return all(v in {"21", "二十一"} for v in versions)
    if key == "interview.implicit_commit":
        versions = re.findall(rf"mysql{_VERSION_GAP}(\d+(?:\.\d+)?)", text)
        return all(v == "8.4" for v in versions)
    if key == "interview.mcp_errors":
        dates = re.findall(r"20(\d\d)\s*[年./-]\s*(\d{1,2})(?:\s*[月./-]\s*(\d{1,2}))?", text)
        return all(y == "25" and m in {"06", "6"} and d in {"", "18"} for y, m, d in dates)
    if key == "interview.chunked_prefill":
        return not re.search(r"\bv\s*(?!1\b)\d+", text, re.ASCII)
    if key == "interview.key_expiry":
        return not re.search(rf"redis{_VERSION_GAP}[0-5](?!\d)", text)
    if key == "interview.python_csv":
        return not re.search(rf"python{_VERSION_GAP}[12](?!\d)", text)
    if key in {"net.http2", "net.websocket"}:
        majors = re.findall(r"http\s*/?\s*([123一二三])(?!\d)", text)
        if key == "net.websocket":
            return not any(v in "23二三" for v in majors)
        return not majors or (
            any(v in "2二" for v in majors) and not any(v in "3三" for v in majors)
        )
    return True


def _in_scope(card: dict[str, str], text: str, languages: set[str], databases: set[str]) -> bool:
    key, source = card["id"], card["source"]
    if not _version_matches(key, text):
        return False
    if key in {"java.volatile", "ds.lru", "ds.lfu", "java.hashmap"} and (
        databases
        or re.search(r"\b(?:allkeys|volatile)[-_](?:lru|lfu|ttl|random)\b", text, re.ASCII)
    ):
        return False
    if key in {"java.pool", "interview.pool"} and re.search(r"forkjoinpool|虚拟线程", text):
        return False
    if key == "interview.array_view" and re.search(r"pandas|列表|\blist\b", text, re.ASCII):
        return False
    if key == "interview.visibility_timeout" and re.search(r"kafka|rabbitmq", text):
        return False
    if key in {"interview.prefix_cache", "interview.chunked_prefill"} and re.search(
        r"sglang|tensorrt", text
    ):
        return False
    if key == "net.handshake" and re.search(r"\b(?:tls|ssl|mqtt)\b", text, re.ASCII):
        return False
    if (
        key == "db.explain"
        and re.search(r"\bexplain\s+\S", text, re.ASCII)
        and not re.search(
            r"sql|数据库|执行计划|慢查询|查询优化|\bexplain\s+(?:analyze|select)\b", text, re.ASCII
        )
    ):
        return False
    if source.startswith("https://man7.org/") and re.search(r"windows|macos|freebsd", text):
        return False
    if source.startswith("https://redis.io/") and databases - {"redis"}:
        return False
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


_PUBLIC_TERMS = {
    c.id: frozenset(re.findall(r"(?<![a-z0-9_])[a-z][a-z0-9_]*(?![a-z0-9_])", c.cues))
    for c in public_cards._CARDS
    if not c.id.startswith("algo.")
}


def _independent_hits(text: str) -> dict[str, dict[str, str]]:
    # Only split two complete clauses. Never remove a language qualifier
    # or infer the topic of a pronoun from the excluded side.
    parts = re.split("[,;]", text.strip().rstrip("。?.!"))
    if len(parts) != 2:
        return {}
    first, second = (part.strip() for part in parts)
    if _AMBIGUOUS.search(first):
        first, second = second, first
    excluded = re.fullmatch(
        r"(?:不涉及|不要(?:讲|讨论|解释)|不讨论|不考虑)\s*([a-z]+(?:\s*和\s*[a-z]+)?)", second
    )
    if (
        not excluded
        or _AMBIGUOUS.search(first)
        or re.search(r"它|其|上述|前者|后者|不|而|除|别|和|与", first)
    ):
        return {}

    # Require an explicit domain plus a concept. Both the included and
    # excluded terms must be independently attested by the public catalog.
    # Do not borrow an implementation qualifier from the negative clause.
    match = re.fullmatch(
        r"(?:请)?(?:只)?(?:解释|说明|介绍|讲解)\s*([a-z]+)(?:\s+[a-z]+|\s*[\u4e00-\u9fff]{2,20})"
        r"(?:\s*的[\u4e00-\u9fff]{2,12})?",
        first,
    )
    if not match:
        return {}
    hits = _eligible(first)
    if len(hits) != 1:
        return {}
    key = next(iter(hits))
    family = key.partition(".")[0]
    terms = _PUBLIC_TERMS.get(key, frozenset())
    words = set(re.findall(r"[a-z]+", first))
    if not terms or words - terms - {family} or not words & terms:
        return {}
    if family in _LANGUAGES and match[1] != family:
        return {}
    for term in excluded[1].replace(" ", "").split("和"):
        if (
            term in terms
            or term in words
            or not any(
                topic.startswith(family + ".") and term in vocabulary
                for topic, vocabulary in _PUBLIC_TERMS.items()
            )
        ):
            return {}
    return hits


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
        or has_local_definition(text)
    ):
        return []

    eligible = _independent_hits(text) if _AMBIGUOUS.search(text) else _eligible(text)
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
