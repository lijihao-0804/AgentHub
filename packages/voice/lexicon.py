"""Conservative ASR corrections shared by visible transcripts and routing.

Use a spelling dictionary and complete hotwords, inspired by
https://github.com/openai/whisper/blob/main/whisper/normalizers/english.py
https://github.com/wenet-e2e/wenet/blob/main/wenet/utils/context_graph.py
No fuzzy matching, number rewriting or cross-turn state.
"""

import re

# Match spelled letters, not arbitrary word splits ("red is", "a pi").
# Longer spellings win over a prefix such as HTTP inside HTTPS.
_WORDS = (
    "HTTPS HTTP TCP UDP DNS TLS SSL RPC gRPC REST API URL URI CDN IP NAT "
    "SSE JWT JSON XML CORS CSRF XSS JVM JDK JRE JIT JMM JDBC JPA AQS CAS "
    "GC CPU GPU GIL IO NIO AIO OOM SQL MySQL NoSQL PostgreSQL MVCC ACID "
    "WAL RDB AOF TTL LRU LFU MQ ACK QPS TPS RTT BFS DFS RAG LLM Redis Kafka"
).split()
_SPELLINGS = {" ".join(word.lower()): word for word in _WORDS}
# Leave "no" as a separate negator in "no S Q L". Fully spelled
# "N O S Q L" remains available through _WORDS.
_SPELLINGS.update(
    {
        "my s q l": "MySQL",
        "my sql": "MySQL",
        "m y sql": "MySQL",
        "postgre sql": "PostgreSQL",
        "postgre s q l": "PostgreSQL",
        "http s": "HTTPS",
        "g rpc": "gRPC",
        "rabbit mq": "RabbitMQ",
        "rabbit m q": "RabbitMQ",
        "rocket mq": "RocketMQ",
        "rocket m q": "RocketMQ",
        "spring boot": "Spring Boot",
        "web socket": "WebSocket",
    }
)
_SPELLING = re.compile(
    r"(?<![a-z0-9_])(?:"
    + "|".join(key.replace(" ", r"[ \t　]+") for key in sorted(_SPELLINGS, key=len, reverse=True))
    + r")(?![a-z0-9_])",
    re.I | re.ASCII,
)
# Only use folded ASCII for searching. Unmatched spans retain their width.
_WIDTH = str.maketrans({n: n - 0xFEE0 for n in range(0xFF01, 0xFF5F)})


def _spell(value: str) -> str:
    parts = []
    start = 0
    folded = value.translate(_WIDTH)
    for match in _SPELLING.finditer(folded):
        key = " ".join(match[0].lower().split())
        replacement = _SPELLINGS[key]
        # A standalone G following a quantity can be a unit. Keep it
        # separate when the remaining letters already form an acronym.
        offset = match.start()
        if (
            key.startswith("g ")
            and replacement[1:] in _WORDS
            and re.search(r"\d[ \t　]+$", folded[:offset])
        ):
            offset = match.end() - len(match[0].split(maxsplit=1)[1])
            replacement = replacement[1:]
        parts.extend((value[start:offset], replacement))
        start = match.end()
    return "".join(parts) + value[start:]


# Require a specific neighbour for common words. Keep the neighbour unchanged.
_COMPOUNDS = (
    # A pool operation disambiguates only this occurrence, even in a
    # government system. Keep the geographical veto for weaker cues below.
    (
        r"(?:县城|线成|现成)(?=池[ \t　]*的?(?:阻塞|死锁|饱和|拒绝策略|任务队列|"
        r"核心线程|最大线程|队列积压|线程数|调优|扩容|缩容|打满))",
        "线程",
    ),
    (
        r"(?:哈西|哈细|哈稀)(?=表(?!演|彰|示|达|态|现)|冲突|碰撞|函数|映射|桶|算法|值|码|索引)",
        "哈希",
    ),
    (r"(?<=同一)事物(?=(?:内|中|里)?(?:同时|一起)?(?:写入|写库|落库|更新两张表|插入记录))", "事务"),
    (r"(?<!新)事物(?=隔离|回滚|提交|传播|一致性|原子性|日志|管理器)", "事务"),
    (r"(?:死琐|死所)(?=检测|预防|避免|产生|解除|条件)", "死锁"),
    (r"(?<=数据库)事物|(?<=分布式)事物|(?<=本地)事物(?=表|提交|回滚)", "事务"),
    (r"(?<=消息)对列|(?<=阻塞)对列|(?<=无界)对列|(?<=有界)对列|(?<=栈和)对列", "队列"),
    (r"(?<=三次)握首", "握手"),
    (r"(?<=四次)挥首", "挥手"),
    # "持的" can be a verb introducing the resource held by a thread.
    (r"线程持(?=的?(?:参数|拒绝|满了|队列|大小|配置|调优|核心)|$)", "线程池"),
    (r"(互斥|悲观|乐观|分布式|读写)琐", r"\1锁"),
    (r"(?<=线程)安[权泉]", "安全"),
    (r"(?<=线程和)进城|进城(?=[和与]线程)", "进程"),
)
_GEO = re.compile(
    r"城市|县域|乡镇|农村|地理|政府|政务|县市|城乡|县城之间|区域|地方|县里|"
    r"城镇|乡村|交通|就业|旅游|居民|市民|治安|社区|扶贫|山区|街道|县委|发展|招商|"
    r"县城(?:锁匠|锁店|通信(?:基站|网络|设施))"
)

# A rejected reading or a literal name is evidence, even when a hotword
# would normally be compelling. Keep the span *before* spelling expansion.
# Limit the veto to that clause so the actual question can still normalize.
_VERBATIM = re.compile(
    r"(?:变量|字段|参数|函数|表|列|类|文件|项目|产品|接口|服务|用户)名(?:称)?(?:叫|是|为|叫作|叫做|[:：])"
    r"|(?:原文|原话|字面量|原样保留|不要替换|不要改写|照读|我说的是|我指的是)"
    r"|(?<!是)不是|并非|别把|不要把|不叫|没说|不要说|不读作"
)
_RETRACTED = re.compile(r"说错了|听错了|识别错了|口误|我重说")
_RESTART = re.compile(r"[,，]\s*(?:不对[,，]|我?说错了|口误|更正一下|我重说)")
_PROSE = re.compile(r"[^。！？!?；;，,\r\n]+")
_THREAD = re.compile(
    r"面试|考官|出题|一道|编程|开发|并发|多线程|进程|锁|技术题|操作系统|"
    r"(?<![a-z0-9_])(?:Java|JVM|CPU)(?![a-z0-9_])",
    re.I,
)


def _clause(match: re.Match[str]) -> str:
    text = match[0]
    if _RETRACTED.search(text) or _RESTART.match(match.string, match.end()):
        return text
    literal = _VERBATIM.search(text)
    if literal:
        return _correct_clause(text[: literal.start()]) + text[literal.start() :]
    return _correct_clause(text)


def _correct_clause(text: str) -> str:
    text = _spell(text)
    # Keep the historical name and the mathematical constant intact outside
    # the technical compound. Never use homophones as global substitutions.
    if "余弦" in text and not re.search("点击率|点击量|点击数|点击信号|点击行为|点击数据", text):
        text = re.sub(
            r"(?<=余弦)(相似度)?(换成|换为|改用|改为|改成)点击(?=后|之后|相似度|$)",
            r"\1\2点积",
            text,
        )
    if re.search(r"快递|快件|包裹|投递|分拣", text) and not re.search(
        r"变量名|字段名|术语|物头镜|头部", text
    ):
        text = re.sub(
            r"(?<![动货实宠生植食物])物头(?=监控|追踪|告警|率|统计|识别|事件)", "误投", text
        )
    if re.search(r"订单量|转化率|成交率|支付率|退款率", text) and not re.search(
        r"变量名|字段名|术语|比分|比数量|比数据", text
    ):
        text = re.sub(
            r"(成交|交易|支付|退款)比数(?=算|计算|作为|作分|除以|统计|来算|$)", r"\1笔数", text
        )
    if re.search("重排|召回|嵌入|相似度|近邻", text) and not re.search("人名|历史|史记", text):
        text = re.sub("项梁(?=检索|搜索|数据库)", "向量", text)
    if re.search("数组|矩阵|切片|广播机制|ndarray", text, re.I) and not re.search(
        "圆周率|常量|变量名|函数名", text
    ):
        text = re.sub(r"(?<![a-z0-9_])num(?:ber)?\s+pi(?![a-z0-9_])", "NumPy", text, flags=re.I)
    for pattern, replacement in _COMPOUNDS:
        text = re.sub(pattern, replacement, text)
    if not _GEO.search(text):
        text = re.sub(
            r"(?:县城|线成)(?=池(?!塘|水)|锁|上下文|调度器|安全性|阻塞|唤醒|死锁|切换|同步机制)"
            r"|现成(?=池(?!塘|水))",
            "线程",
            text,
        )
        if _THREAD.search(text):
            text = re.sub(
                r"(?:县城|线成)(?=协作|通信|协同|调度|同步|互斥|安全|共享|数(?!据|量))"
                r"|(?<=进程和)(?:县城|线成)|(?<=进程与)(?:县城|线成)"
                r"|(?:县城|线成)(?=[和与]进程)",
                "线程",
                text,
            )
    if re.search(
        r"数据库|脏读|幻读|可重复读|(?<![a-z0-9_])(?:MySQL|SQL|InnoDB|MVCC|ACID)(?![a-z0-9_])",
        text,
        re.I,
    ):
        text = re.sub(r"(?<!新)事物(?=的?四大特性|的?隔离|的?提交|的?回滚|边界|开启)", "事务", text)
        text = re.sub(r"幻渡|幻度", "幻读", text)
    if re.search(r"消息|接口|支付|消费端|重试|去重|扣款|请求|重复投递", text):
        text = re.sub(r"(?:密等|幂灯|米等)(?=性|键|校验|设计|处理|保证)", "幂等", text)
    if re.search(r"缓存|分布式锁|持久化|哨兵模式|AOF|RDB|SETNX|过期策略", text, re.I):
        text = re.sub(r"瑞迪斯|雷迪斯|瑞地斯|瑞得斯", "Redis", text)
    if re.search(
        r"消息队列|偏移量|消费者组|重复消费|消息积压|分区副本|投递语义", text
    ) and not re.search(r"小说|作家|文学|作品|变形记|城堡|阅读|作者", text):
        text = text.replace("卡夫卡", "Kafka")
    return text


_ENGINEERING_ROLE = re.compile(
    r"后端|服务端|软件工程|软件开发|中间件|程序员|安卓开发|并发编程|\bjava\b|\bjvm\b",
    re.I,
)
_POOL_REQUEST = re.compile(
    r"(?:请|麻烦|能不能|可以|再|你|帮我|想让你|我想|我想让你){0,4}"
    r"(?:考我|问我|给我出|出|来|聊聊|讲讲)(?:一下|一[道个]|个|道)?(?:关于|有关)?"
    r"(?P<term>(?:现成|县城|线成|线程)[池词持迟值])"
    r"(?:的|相关的?)?(?:面试题|问题|技术题|题目|题|原理|参数|拒绝策略|工作原理)"
    r"(?:吧|吗|好吗)?[。！？?!]?"
)


def interview_terms(value: str, role: str) -> str:
    """Disambiguate only an explicit topic request in an opted-in software role."""
    if _ENGINEERING_ROLE.search(role) and (match := _POOL_REQUEST.fullmatch(value.strip())):
        return value.replace(match["term"], "线程池", 1)
    if _ENGINEERING_ROLE.search(role) and re.search(r"队列|线程池|入队|扩容", value):
        return re.sub(r"^(\s*)和新线程(?=都?忙|数|已满)", r"\1核心线程", value)
    return value


def _correct_prose(value: str) -> str:
    # The end of a claim often sounds like a request for a rebate. Require
    # both a logical assertion and a final example request, never a sales context.
    if re.search(r"一定|必然|肯定|是否成立|保证|总是|永远", value) and not re.search(
        r"优惠|促销|返现|消费|折扣|满减|佣金|返款|电商|购物|商家|会员|补贴|活动|下单|购买|返点",
        value,
    ):
        value = re.sub(
            r"([吧吗么?？!！，,。]\s*(?:请)?(?:举|给|构造|提供)(?:我)?(?:一?个)?(?:数字|数值)?)"
            r"返利(?=(?:吧|吗)?[。！？?! ]*$)",
            r"\1反例",
            value,
        )
    return _PROSE.sub(_clause, value)


# Split before width folding. Doubled SQL delimiters form adjacent literals,
# and escaped delimiters stay inside their literal. An apostrophe within an
# English word cannot start a quoted span. Allow SQL's Unicode string prefix.
_QUOTES = {
    "「": "」",
    "『": "』",
    "“": "”",
    "‘": "’",
    '"': '"',
    "'": "'",
    "＂": "＂",
    "＇": "＇",
    "`": "`",
}
_LITERAL = re.compile(
    "("
    + "|".join(
        (r"(?<![A-Za-z])[Nn]?" if left in "'＇" else "")
        + re.escape(left)
        + rf"(?:\\.|[^{re.escape(right)}\\])*"
        + re.escape(right)
        for left, right in _QUOTES.items()
    )
    + ")",
    re.DOTALL,
)
_SCAN_QUOTES = str.maketrans({q: '"' for q in (*_QUOTES, *_QUOTES.values())})


def speech_field_projection(value: str) -> str:
    """For private-field checks only. Never emit this folded representation."""
    return _spell(" ".join(value.translate(_WIDTH).translate(_SCAN_QUOTES).split()))


def correct_terms(value: str, *, normalize_prose: bool = False) -> str:
    """Leave quoted spans verbatim in both the transcript and model input."""
    parts = _LITERAL.split(value)
    for i in range(0, len(parts), 2):
        prose = parts[i]
        if normalize_prose:
            # Only fold full-width ASCII. NFKC would change n² and ①.
            prose = re.sub(r"\s+", " ", prose.translate(_WIDTH))
        parts[i] = _correct_prose(prose)
    result = "".join(parts)
    return result.strip() if normalize_prose else result
