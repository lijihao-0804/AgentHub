"""Conservative pre-speech checks for direct technical answers, not interview prompts.

Match a complete assertion (including its polarity), never infer truth from a
yes/no reply, a missing detail, or the wording of retrieved text. Corrections
are fixed Mandarin speech, like policy._EXPERT. None means abstention.
"""

import re
import unicodedata
from dataclasses import dataclass

from .contracts import MAX_SPEECH_CHARS
from .grounding import _LANGUAGES, _scope_pattern, has_local_definition
from .verification import numeric_correction


@dataclass(frozen=True)
class _Rule:
    topic: re.Pattern[str]
    contradiction: re.Pattern[str]
    correction: str
    cards: frozenset[str]
    exclude: re.Pattern[str] | None


def _rule(topic: str, claim: str, correction: str, cards: str = "", exclude: str = "") -> _Rule:
    return _Rule(
        re.compile(topic, re.ASCII),
        re.compile(claim, re.ASCII),
        correction,
        frozenset(cards.split()),
        re.compile(exclude, re.ASCII) if exclude else None,
    )


# Match spaces between English words, but tolerate ASR spaces at Han boundaries.
_HAN_GAP = re.compile(r"(?<=[一-鿿]) | (?=[一-鿿])")
_OTHER_VM = (
    _scope_pattern("|".join(terms for name, terms in _LANGUAGES.items() if name != "java"))
    + r"|\bclang\b"
)
_INC = r"(?:[a-z_]\w*\+\+|\+\+[a-z_]\w*|自增|递增|复合|读改写)(?:操作)?"
_MAX = r"(?:最大线程数|最大线程数量|maximumpoolsize)"
_RULES = (
    # RFC 9293 §3.7 and interview.framing.
    _rule(
        r"\btcp\b|字节流|粘包|拆包",
        r"tcp(?:协议|字节流)?(?:本身|天然|默认)?(?:一定|总是)?(?:能|会|可以)?"
        r"(?:保证|保留|保持|维护|提供|自带|有)(?:了)?(?:应用层|应用)?的?"
        r"(?:消息|报文|发送|数据包)(?:的)?边界"
        r"|tcp(?: itself)? (?:always )?(?:preserves|maintains|guarantees|retains|has) "
        r"(?:application )?message boundaries"
        r"|tcp(?:是|属于)面向(?:消息|报文)的(?:协议|传输协议)?"
        r"|tcp is (?:a )?message[- ]oriented(?: protocol)?",
        "TCP 提供有序字节流，不保留消息边界，接收端要按协议分帧并保留未收全的数据。",
        "net.transport net.framing interview.framing",
    ),
    # JLS §17.4.5, §17.7. A single volatile access is not a compound update.
    _rule(
        r"\bvolatile\b|可见性|原子性|自增",
        rf"(?:java中|单靠|仅靠|只用)?volatile(?:关键字|变量)?(?:本身|就|也)?"
        rf"(?:(?:能够|能|可以|会)?(?:保证|保障|确保)(?:可见性[和与及])?{_INC}的?原子性"
        rf"|(?:能|可以)?让{_INC}(?:成为|变成)原子操作|{_INC}是原子(?:的|操作)"
        r"|(?:不能|不|无法)保证(?:内存)?可见性)"
        r"|(?:java )?volatile (?:does not|doesn't|cannot) guarantee (?:memory )?visibility"
        r"|(?:java )?volatile(?: alone)? (?:makes (?:increments?|i\+\+) atomic"
        r"|guarantees (?:atomic (?:increments?|i\+\+)|atomicity of (?:increments?|i\+\+)))",
        "Java 的 volatile 保证可见性，但不能保证自增整体原子性，可用原子计数器或锁。",
        "java.volatile",
        _OTHER_VM,
    ),
    _rule(
        r"\bhashmap\b|哈希表",
        r"(?:java的?|普通)?hashmap(?:本身|默认|天然)?(?:是|保证|支持)?线程安全的?"
        r"|(?:java )?hashmap is (?:inherently |always )?thread[- ]safe(?: by default)?",
        "Java 的 HashMap 本身不保证线程安全，并发写入可以使用并发映射或外部同步。",
        "java.hashmap",
        _OTHER_VM,
    ),
    # OpenJDK ThreadPoolExecutor.execute: addWorker(core), offer, addWorker(non-core).
    _rule(
        r"无界(?:阻塞|任务|工作)?队列|\bunbounded (?:work )?queue\b",
        rf"(?:(?:使用|采用|用了|用)?无界(?:阻塞|任务|工作)?队列(?:时|下|后)?,?)?"
        r"(?:java)?(?:线程池|threadpoolexecutor)?(?:一定|必然|总是|仍然|通常)?"
        rf"(?:就会|会|将|优先|先|直接|自动){{1,2}}(?:扩容|扩展|扩张|扩|增长|创建)到{_MAX}"
        r"(?:再入队|才入队)?"
        r"|(?:with an unbounded queue, )?(?:the pool|threadpoolexecutor) "
        r"(?:will |always )?(?:grows?|expands?) to maximumpoolsize(?: before queueing)?",
        "Java 线程池使用无界队列时，核心线程忙后通常先排队，最大线程数一般不起作用。",
        exclude=_OTHER_VM + r"|有界|同步队列|synchronousqueue|\bbounded\b|改用|换成|不是无界",
    ),
    # SQL isolation and actual execution, db.isolation / interview.sql_plan.
    _rule(
        r"读已提交|读提交|脏读|隔离级别|\bread committed\b|\bdirty reads?\b",
        r"(?:读已提交|读提交|read committed)(?:隔离级别)?(?:下|中)?,?"
        r"(?:仍然|依然|仍|也)?(?:允许|可能出现|可能发生|会出现|会发生|会有|能发生)脏读"
        r"|read committed (?:still )?(?:allows|permits) dirty reads?",
        "按 SQL 标准，读已提交禁止脏读，但同一事务两次读取仍可能得到不同的已提交值。",
        "db.isolation",
        r"snapshot|快照隔离|非标准|自定义",
    ),
    _rule(
        r"\bexplain\b|执行计划",
        r"explain analyze(?:只(?:会)?(?:估算|生成计划|给出执行计划),?)?"
        r"(?:不会|不|从不)(?:真的|实际|真正)?执行(?:任何)?(?:查询|语句|sql|sql语句)?"
        r"|explain analyze (?:does not|doesn't|never) (?:actually )?"
        r"(?:execute|run)(?: the (?:query|statement))?",
        "在 MySQL 和 PostgreSQL 中，执行计划命令加上 ANALYZE 会实际执行查询。",
        "interview.sql_plan db.explain",
        r"sqlite|oracle|sql server|模拟|dry run",
    ),
    # RFC 9110 §3.7. Only role reversal, not the destination of forwarded traffic.
    _rule(
        r"正向代理|反向代理|(?:forward|reverse) prox(?:y|ies)",
        r"正向代理(?:是)?代表(?:的?是)?(?:源站|服务端|服务器)(?:的)?"
        r"|反向代理(?:是)?代表(?:的?是)?客户端的?"
        r"|(?:a )?forward proxy represents (?:the )?(?:origin )?server"
        r"|(?:a )?reverse proxy represents (?:the )?client",
        "正向代理代表客户端发起请求，反向代理作为服务端入口把请求转交上游。",
        "interview.proxy",
    ),
    # RFC 9110 §9.2.2. No inference about a particular endpoint or implementation.
    _rule(
        r"\bhttp\b|幂等|\bidempotenc[ey]\b",
        r"(?:http )?post(?:方法|请求)?(?:默认|天然|一定|总是)(?:是幂等的?|具有幂等性)"
        r"|(?:http )?post is (?:always |inherently )?idempotent by default"
        r"|(?:http )?post is (?:always|inherently) idempotent"
        r"|(?:http)?幂等(?:性)?(?:就)?(?:要求|意味着)(?:每次)?(?:响应|返回)码(?:必须)?相同",
        "HTTP 幂等看重复请求的预期效果，响应码可以不同，POST 默认没有幂等保证。",
        "interview.http_idempotence",
    ),
    _rule(
        r"至少一次|at[ -]least[ -]once|重复投递|消息投递",
        r"至少一次(?:投递|交付|送达|消费)?(?:语义|机制)?(?:就|本身)?(?:保证|确保)?"
        r"(?:消息)?(?:绝对|一定|永远)?(?:不会|不可能)(?:发生|出现|被)?重复(?:投递|消费|处理)?"
        r"|at[ -]least[ -]once delivery (?:guarantees no duplicates|prevents duplicates"
        r"|never delivers duplicates|guarantees exactly[ -]once processing)",
        "至少一次投递允许重复，消费端要用稳定的业务标识做幂等处理。",
        "interview.delivery",
    ),
    _rule(
        r"超时|扣款|\btime(?:d? out|out)s?\b",
        r"(?:请求|支付|扣款|调用|接口)?超时(?:就)?(?:说明|意味着|证明|代表|等于)"
        r"(?:服务端|对端|请求|支付|扣款|操作|业务)(?:肯定|一定|必然|绝对)"
        r"(?:失败了?|没(?:有)?执行|未执行|没(?:有)?成功|未成功|没扣款)"
        r"|(?:a |the )?timeout (?:proves|guarantees) (?:that )?the "
        r"(?:request|payment|operation) (?:failed|was never executed)",
        "请求超时只说明没有及时收到结果，产生外部影响的操作要先核对原请求的结果。",
        "interview.retry",
    ),
)


def _normalize(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).lower().replace("’", "'")
    return _HAN_GAP.sub("", " ".join(folded.split()))


_QUALIFICATION = re.compile(
    r"(?:^|[。!;,.])\s*(?:但|不过|而是|却|只在|只有|仅在|要看|取决于|应当改为)"
    r"|误解|误以为|反例|不严谨|不正确|不能这么说|说反了|不一定成立|是错的"
    r"|\b(?:not true|misconception|only when|only in)\b"
)


def check_answer(question: str, answer: str, evidence: list[dict]) -> str | None:
    """Check the first declarative clause before releasing any answer text or PCM.

    Pass a runtime speech segment or final short answer, not arbitrary token prefixes.
    Only an explicit question topic or a matching local card ID can select a rule.
    Evidence prose is untrusted. No inference about subsequent sentences or turns.
    """
    if not question or not answer or len(question) > 300 or len(answer) > MAX_SPEECH_CHARS:
        return None
    topic, text = _normalize(question), _normalize(answer)
    if not topic or not text or has_local_definition(topic):
        return None
    # Use untouched literals: NFKC can turn a superscript into another digit.
    if correction := numeric_correction(question, answer):
        return correction
    ids = {
        card["id"]
        for card in evidence[:2]
        if isinstance(card, dict) and isinstance(card.get("id"), str)
    }
    # Never strip arbitrary words before a claim: they may negate or quote it.
    # A comma can also introduce a condition or a refutation, so abstain on those.
    if _QUALIFICATION.search(text) or re.search(
        r'[?“”「」『』"]|说法|误区|错误|错了|[。!;,]错[,。!]|不对|并非|不是这样|不成立'
        r"|除非|仅当|前提|如果|假如|对吗|其实不|恰恰相反|更正|不准确|[。!;]不[,。!]"
        r"|\b(?:false|wrong|incorrect|myth|unless|if|except|provided|but|however)\b",
        text,
    ):
        return None
    # Only an unambiguous recommendation and explicit tie + contiguous
    # requirement. "RANK skips places" in an explanation is not a recommendation.
    # https://www.postgresql.org/docs/current/functions-window.html
    if (
        "interview.ranking" in ids
        and re.search("同分|并列|相同分数|分数相同|比分一样|分数一样", topic)
        and re.search(
            r"不跳号|不跳过|不留空|排名连续|名次连续|没有断档"
            r"|第一.{0,16}(?:紧接|希望|排|下一个|下一位|之后|后面|接着).{0,5}第二",
            topic,
        )
        and not re.search(
            r"不连续|不要|不需要|举例|不想|不希望|为什么|第三|相比|对比|"
            r"不要求|无需|不必|并非|不保证|不考虑|不强制|可以跳|允许跳|不能并列|不并列",
            topic,
        )
        and re.match(
            r"^(?:窗口函数)?(?:应当|应该|应|可以|建议|请|可|需要|要)?"
            r"(?:选用|选择|选|用|采用|使用)\s*(?:rank|row_number)(?:\s*\(\))?\s*(?:[。!,;]|$)",
            text,
        )
    ):
        return "并列后名次连续，用 DENSE_RANK 密集排名。并列第一后紧接第二，普通 RANK 会跳号。"
    first = re.split(r"[。!;.]", text, maxsplit=1)[0].strip().removesuffix(",")
    first = re.sub(r"^(?:是的|对|没错|当然|yes|correct),\s*", "", first)
    # A short assertion and its consequence may share one runtime segment.
    first = re.split(r",\s*(?:所以|因此|因而|so\b|therefore\b)", first, maxsplit=1)[0]
    for rule in _RULES:
        if not (rule.topic.search(topic) or rule.cards & ids):
            continue
        if rule.exclude and rule.exclude.search(topic + " " + text):
            continue
        if rule.contradiction.fullmatch(first):
            return rule.correction
    return None
