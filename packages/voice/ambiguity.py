"""Text-only review hints for normalized technical questions.

Context phrases and number boundaries motivated by WeNet and Whisper:
https://github.com/wenet-e2e/wenet/blob/main/wenet/utils/context_graph.py
https://github.com/openai/whisper/blob/main/whisper/normalizers/english.py
No acoustic scores are available. Never return a replacement transcript.
"""

import re
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Ambiguity:
    risk: bool
    reason: str
    guidance: str
    force_reasoning: bool


_CLEAR = Ambiguity(False, "none", "", False)
_ORDERED = Ambiguity(
    False, "ordered_steps", "按给定顺序逐步核对操作前提、中间状态和最终结果。", True
)
_PRESERVE = "保留数字、单位、否定和项目事实，歧义影响结论时先澄清。"
_NUMBER = Ambiguity(
    True,
    "question_number",
    "区分疑问词与数值断言，按已知条件独立验算，勿倒推迎合末尾数字。" + _PRESERVE,
    True,
)
_REPAIR = Ambiguity(True, "self_repair", "只采纳明确改口的部分，核对修正范围。" + _PRESERVE, False)
_TERM = Ambiguity(True, "term_conflict", "结合上下文核对同音术语，勿擅自替换。" + _PRESERVE, False)

# Require a restart or explicit repair. Logical contrasts and negative
# assertions alone give no evidence of a speech repair.
_RESTART = re.compile(
    r"说错了|口误了|讲错了|更正一下|改口说|我重新说|我说反了|刚才口误|"
    r"(?:^|[,。;!?，；！？])(?:呃|哦|啊)?(?:不对|口误|说反了|更正|我重说)"
    r"(?:[,。;!?，；！？]|应该是|我是说|是|改成)|"
    r"[,，]不[,，]|不对[,，]?(?:应该是|我是说)|(?<=[\d零一二三四五六七八九十])不对是"
)
_TERM_PAIR = re.compile(
    r"(?<![巴东能足])(?:西|够|狗|沟|勾|加瓦|派森)语言(?:中|里|的|编程|如何|怎么|[,.，。?？]|$)|"
    r"(?<![巴东能足])(?:派森|加瓦|爪哇|够|狗|西)(?:的|里|中|里面){0,2}"
    r"(?:编译器|解释器|协程|指针|切片|泛型|垃圾回收|浮点数|整型|字符串|运算符)|"
    r"(?:进城|县城|线成)(?:的)?(?:调度|互斥|并发|阻塞|争用|共享内存)|"
    r"(?:事物|事务所)(?:的)?(?:隔离级别|回滚|原子性)|"
    r"递归(?:调佣|掉用)|(?:占|站)(?:顶元素|溢出异常)"
)
_ORDER = re.compile(
    r"(?<!优)先.{1,60}?(?:再|然后|随后|接着|最后)|"
    r"(?:初始|起初|原来|开始时|一开始).{1,60}?(?:再|然后|接着|随后|之后|改成|最后)|"
    r"依次|连续|接连|第一步.{1,60}第二步|然后|接着|随后|[,，]再"
)
_CHANGE = re.compile(
    r"插入|删除|移除|加入|放入|取出|拿走|写入|读出|更新|交换|移动|替换|执行|"
    r"调用|提交|回滚|弹出|推入|压入|[出入][栈队]|增加|减少|修改|翻转|"
    r"[加减乘除](?=[上去以了零一二三四五六七八九十两\d])|"
    r"(?<![a-z0-9_])(?:push|pop|enqueue|dequeue|insert|delete|put|get)(?![a-z0-9_])",
    re.I | re.ASCII,
)
_EXPLAIN = re.compile(r"(?:再|然后|随后|接着)(?:讲|说|解释|介绍|说明|描述)")
_SEPARATOR = re.compile(r"[,，、;；。]|再|后|接着|随后|然后")
_OUTCOME = re.compile(
    r"结果|最后|最终|剩|此时|现在|变成|得到|返回|输出|取值|多少|几|哪个|什么|"
    r"哪一个|能否|是否|会不会|对吗|[?？]"
)
# A single 七 may be 几. Do not match a digit inside a quantity, ordinal,
# identifier, signed value or decimal. A question mark alone can equally
# well be a request to confirm a concrete value.
_NUMERIC_TAIL = re.compile(
    r"(?:等于|是|为|剩下?|得到|输出|返回|变成|取到|有)"
    r"[七7７](?:呢|啊|呀)?[。.!！?？]*$"
)
_SEEK = re.compile(r"请问|求出|求解|算出|算一下|怎么算|想知道|分别|到底|究竟")
_NEGATED = re.compile(r"(?:不|未|没|并非)(?:可能|一定|应该|必然|可以|会|能|应|必|再)?$")
_COMPUTE = re.compile(r"[\d零一二三四五六七八九十百千万两)](?:加|减|乘|除|取余|[+\-×÷*/])")
_CONFIRM = re.compile(
    r"是不是|是否|对不对|确认|验证|已知结果|实测|测得|我们项目|"
    r"(?:[不还就正已都仍]是|不等于|没有|不为|认为|设为|定为)[七7７](?:呢|啊|呀)?[。.!！?？]*$|"
    r"(?:项目|上限|下限|阈值|实际|记录|指定|设定|配置|固定|初始|默认|假设|已知|"
    r"明确|恰好|应该|肯定|一定)"
    r"[^,，。;；?!？！]{0,8}(?:是|为)[七7７][。.!！?？]*$"
)


def _ordered_changes(text: str) -> bool:
    if _EXPLAIN.search(text):
        return False
    changes = _CHANGE.finditer(text)
    first = next(changes, None)
    if first is None:
        return False
    if _ORDER.search(text):
        return True
    # Two verbs in one noun phrase (e.g. 插入和删除) do not imply a trace.
    return any(_SEPARATOR.search(text, first.end(), other.start()) for other in changes)


def assess(text: str) -> Ambiguity:
    """Flag possible recognition conflicts independently of trace complexity."""
    words = " ".join(text.split())
    s = words.replace(" ", "")
    # Compact Mandarin ASR spacing without joining a command to its operand.
    ordered = _ordered_changes(re.sub(r"(?<![a-zA-Z0-9_]) | (?![a-zA-Z0-9_])", "", words))
    tail = _NUMERIC_TAIL.search(s)
    suspect = bool(
        tail
        and not _NEGATED.search(s, 0, tail.start())
        and not _CONFIRM.search(s)
        and (ordered or _SEEK.search(s) or _COMPUTE.search(s))
    )
    repair = bool(_RESTART.search(s))
    term = bool(_TERM_PAIR.search(s))
    trace = ordered and bool(tail or _OUTCOME.search(s))
    if not (repair or term or suspect):
        return _ORDERED if trace else _CLEAR
    primary = _REPAIR if repair else _TERM if term else _NUMBER
    guidance = primary.guidance
    if term and repair:
        guidance = "核对同音术语。" + guidance
    if suspect and (repair or term):
        guidance = "区分疑问词与数值，独立验算。" + guidance
    if trace:
        guidance = "逐步核对状态。" + guidance
    return Ambiguity(True, primary.reason, guidance, trace or suspect)
