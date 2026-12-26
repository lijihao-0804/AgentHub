"""Text-only clarification for an opted-in interview. No transcript rewriting."""

import re
import unicodedata

from .ambiguity import _BROKEN_QUANTITY, _term_conflict
from .lexicon import _LITERAL

# Never interpolate either side of the conversation, even to suggest a spelling.
_VALUE = "这个数值以多少为准？"
_SIGN = "能把正负号和数值一起再说一遍吗？"
_UNIT = "能把这个数值和单位一起再说一遍吗？"
_TERM = "能再说一遍这里的技术名称吗？"
_POLARITY = "这里表达的是肯定还是否定？"
_BOUND = "这个数值的比较条件是什么？"

_REQUEST = re.compile(
    r"\?|请问|请教|我想问|我想知道|你是问|你的意思|怎么|怎样|如何|为什么|什么是|"
    r"什么意思|有什么|有何|区别|区分|比较|对比|换算|解释|讲讲|告诉我|直接回答|"
    r"帮我|是否应该|该不该|好不好|对不对|(?<!还)是不是|[吗呢][。!.]*$"
)
_REPORTED = re.compile(
    r"原话|原文|字面量|变量名|字段名|举例|比如|无论|不管|不论|"
    r"(?:他|她|别人|对方|同事|用户|面试官)(?:刚才)?(?:说|问|提到)|"
    r"(?:(?<!有)没(?:有)?|别|不要)(?:再)?(?:说(?!清)|问|指|用|纠结|确认)|"
    r"(?<!还是)不是|并非"
)
_REPAIR = re.compile(
    r"更正(?:一下)?|纠正一下|改口|口误|说错了|说反了|准确地说|而是|"
    r"(?:^|[,。;])(?:不对(?=[,。;]|是|应该)|确[认定]是|应该是|我是说|我说的是|我指的是)|"
    r"(?:最终|实际|我确认|我确定)(?:是|为|用的是)|以[^,。;]{1,16}为准"
)
_UNSURE = (
    r"(?:不(?:太|大|敢|能)?(?:确定|肯定|清楚)|记不(?:太)?(?:清楚?|准|得)|"
    r"没(?:有)?(?:听|说|讲|记)清楚?|听不清|分不清|忘了|拿不准|说不准|想不起来|"
    r"[搞记]混了|可能[听说记]错了?)"
)
_UNCERTAIN = re.compile(rf"{_UNSURE}|好像是|来着|不知道")
_NUMBER = (
    r"[+正负-]?(?:\d+(?:\.\d+)?|[零〇一二三四五六七八九十百千万两]+(?:点[零一二三四五六七八九]+)?)"
)
_MEASURE = (
    r"(?:毫秒|微秒|纳秒|秒|分钟|小时|字节|%|个百分点|"
    r"(?<![a-z])(?:ms|us|ns|s|kb|mb|gb)(?![a-z]))"
)
_CHOICE = r",?(?:还是|或者?)"
_POS = rf"(?:正[号数]?|加号|加(?={_NUMBER})|\+)"
_NEG = rf"(?:负[号数]?|减号|减(?={_NUMBER})|-)"
_AMOUNT = rf"(?:{_NUMBER}(?:{_MEASURE}|次|个|条|度|元)?)?"
_SIGNS = re.compile(rf"(?:{_POS}{_AMOUNT}{_CHOICE}{_NEG}|{_NEG}{_AMOUNT}{_CHOICE}{_POS})")
_UNITS = re.compile(rf"({_MEASURE}){_CHOICE}(?:{_NUMBER})?({_MEASURE})")
_VALUES = re.compile(rf"{_NUMBER}(?:{_MEASURE}|次|个|条)?{_CHOICE}{_NUMBER}")
_ENTITY = r"(?:[a-z][a-z0-9.+#-]+|线程池?|进程|协程|连接池|事务|索引|队列|缓存|数据库)"
_TERMS = re.compile(rf"{_ENTITY}{_CHOICE}{_ENTITY}")
_OPPOSITES = re.compile(
    rf"(?:有{_CHOICE}没有|没有{_CHOICE}有|肯定还是否定|否定还是肯定|"
    rf"(?P<yes>[\u4e00-\u9fff]{{1,6}}){_CHOICE}(?:不|没有?|未)(?P=yes)|"
    rf"(?:不|没有?|未)(?P<no>[\u4e00-\u9fff]{{1,6}}){_CHOICE}(?P=no))"
)
_BROKEN_NEGATION = re.compile(r"不不(?:会|能|应该|需要|允许|负责|保证)|没没有")
_SLOTS = (
    (_SIGN, r"正负号|正号|负号|数值的符号"),
    (_POLARITY, r"否定词|否定关系|有没有说不|是否说了不|有没有加不|有没有否定"),
    (_UNIT, r"(?<!工作)(?<!所在)(?<!事业)单位|量纲"),
    (_VALUE, r"数字|数值|具体值|(?:重试)?次数|阈值|精确值"),
    (_TERM, r"术语|技术名(?:称|词)|组件名|协议名|框架名|数据库名|中间件名"),
)
_DISPUTED = tuple(
    (
        question,
        re.compile(
            rf"(?:{slot})(?:这块|这个词|字)?,?我?(?:也|还|有点)?{_UNSURE}(?=$|[,。;!]|是(?!否)|了)"
            rf"|{_UNSURE}(?:刚才|具体|准确|这个|这里的|它的|用的|的)*"
            rf"(?:{slot})(?=$|[,。;!]|是(?!否)|用|了|字)"
        ),
    )
    for question, slot in _SLOTS
)

_DURATION = r"(?:延迟|时延|耗时|超时时间|响应时间|等待时间|持续时间|用时|重试间隔)"
_SCALAR = rf"(?:大约|大概|约)?(?:是|为)?{_NUMBER}(?:左右)?[。!.]*"
_TIME_VALUE = re.compile(rf"{_DURATION}(?:设为|设成|降到|降至|升到)?{_SCALAR}$")
_TIME_QUESTION = re.compile(
    rf"{_DURATION}(?:大约|大概|约|通常|的上限)?(?:是|为|设为|降到|有)?(?:多少|多长|多久)"
)
_TIME_UNIT = re.compile(r"秒|分钟|小时|(?<![a-z])(?:ms|us|ns|s)(?![a-z])")


def _prose(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold().replace("−", "-")
    # A single named negator can itself be the disputed word.
    folded = re.sub(r'(?<=说)[“「"]不[”」"]', "不字", folded)
    # A quotation cannot supply either half of a conflict.
    unquoted = re.sub(r"《[^》]*》", "。", _LITERAL.sub("。", folded))
    return "".join(unquoted.split())


def ask(text: str, previous: str) -> str | None:
    """Ask about one unresolved fact. Only an elliptical reply needs the question."""
    reply = _prose(text)
    if not reply or _REQUEST.search(reply):
        return None
    current = _REPAIR.split(reply)[-1].strip(",。;:")
    for sentence in re.split(r"[。;!]", current):
        if not sentence or _REPORTED.search(sentence):
            continue
        if _UNCERTAIN.search(sentence):
            if _SIGNS.search(sentence):
                return _SIGN
            for question, pattern in _DISPUTED:
                if pattern.search(sentence):
                    return question
            units = _UNITS.search(sentence)
            if units and units[1] != units[2]:
                return _UNIT
            for pattern, question in (
                (_VALUES, _VALUE),
                (_OPPOSITES, _POLARITY),
                (_TERMS, _TERM),
            ):
                if pattern.search(sentence):
                    return question

        # The general recognizer also flags repairs and question-like numbers.
        # Neither by itself warrants interrupting the interview.
        if _BROKEN_NEGATION.search(sentence):
            return _POLARITY
        if _term_conflict(sentence):
            return _TERM
        if broken := _BROKEN_QUANTITY.search(sentence):
            return _UNIT if re.match(_NUMBER, broken[0]) else _BOUND

    # Counts are unitless. Only infer a missing time unit from a duration
    # assertion or a bare answer to a delivered duration question.
    prompt = _prose(previous)
    if not _TIME_UNIT.search(prompt + " " + reply) and not _REPORTED.search(reply):
        if _TIME_VALUE.search(reply) or (
            re.fullmatch(_SCALAR, reply) and _TIME_QUESTION.search(prompt)
        ):
            return _UNIT
    return None


# Remove complete, punctuated filler clauses only. Do not normalize the retained
# question: even a leading condition, qualifier or negation belongs to the user.
_FILLER = re.compile(
    r"\s*(?:你好|您好|好的?|好吧|嗯+|我?(?:明白|了解)了|很好|非常好|不错|"
    r"(?:非常)?(?:谢谢|感谢)(?:你|您)(?:的)?(?:回答|分享|介绍|说明|配合)?|谢谢|"
    r"欢迎参加(?:今天的|本次|这次)?(?:模拟)?面试|"
    r"(?:那|现在|那么|接下来|今天|让)?(?:我们|咱们)(?:就|先|直接|现在|来)?"
    r"(?:(?:开始|进行一场)(?:今天的|这次)?(?:模拟)?(?:面试)?|继续|进入下一题|来看下一题)"
    r"(?:吧|了)?|(?:(?:那|那么|接下来)[，,]?\s*)?(?:请问|我(?:想|再|接着)?"
    r"(?:追问|问)(?:一下|一个问题))|"
    r"这是一个(?:非常)?好的问题)"
    r"[ \t]*(?:[，,。!！：:；;\n]|\.(?!\d))+\s*"
)


def trim_opening(answer: str) -> str:
    """Leave answers, stand-alone greetings and substantive lead-ins intact."""
    start = 0
    while match := _FILLER.match(answer, start):
        start = match.end()
    tail = answer[start:]
    if (
        start
        and len(tail.strip()) > 1
        and (
            tail.rstrip().endswith(("？", "?"))
            or re.match(
                r"请(?:你|您)?(?:简要|简单|具体)?(?:说说|谈谈|讲讲|介绍|描述|说明|举例)", tail
            )
        )
    ):
        return tail
    return answer
