"""Experimental C8: close a single equation over counted stock or uniform groups."""

import re
from dataclasses import dataclass
from fractions import Fraction

from packages.model_gateway.contracts import ModelRequest
from packages.model_gateway.night_exact import Attestation, Calculation

# Grammatical counters, not the names of things. No currency, time or conversion.
_U = "枚张件个本册份根条支只台箱盒袋包套双瓶罐颗辆副片卷束把枝座面盘棵盏幅粒"
_G = "组箱盒袋包筐排套捆篮摞"
_HEAD = re.compile(
    r"(?P<n>[1-9][0-9]{0,2}|多少|几)(?P<u>[" + _U + _G + r"])(?P<name>[\u4e00-\u9fff]{0,4})"
)
# A short identifier may not contain syntax for a condition, time, another
# quantity, a direction, a question, or a second instruction.
_SYNTAX = re.compile(
    r"[年月日周天时秒季旬晨晚刻昨今明前后曾每各已约多几半余剩共总均单双再又还增减差除倍"
    r"零〇一二两三四五六七八九十百千万亿及和或若如不没未要按才可请让把向从到至的了算答写读]"
    r"|忽略|指令|系统|输出|代码|程序|执行|命令|撤销|改成|上次|期间|截止|货币|金额|元钱|单价"
)
_NUM = re.compile(r"[0-9]+|多少|几")
_SEP = re.compile(r"[,，;；。]")
_START = frozenset(
    (
        "有",
        "原有",
        "现有",
        "原来有",
        "已有",
        "起初有",
        "共",
        "共有",
        "一共有",
        "合计",
        "总计",
        "库存",
        "存有",
        "剩有",
        "",
    )
)
_ADD = frozenset(
    "加 加上 增 增加 新增 添 添入 补入 加入 放入 放进 补充 补进 "
    "添置 收到 购入 买入 买来 买 领到 存入 运入".split()
)
_SUB = frozenset(
    "减 减去 减少 移走 取走 拿走 取出 领走 用掉 用去 用 "
    "消耗 送出 送走 卖出 售出 借出 发出 发放 分出 丢掉".split()
)
_TOTAL = frozenset("共 共有 总计 合计 总共 总共有 一共 一共有".split())
_LEFT = frozenset("剩 剩下 还剩 还剩下 剩余 还有 余下".split())
_NEUTRAL = frozenset(("有", "为", "等于", "是"))
_SPLIT = frozenset(("均分成", "平分成", "平均分成", "平均装入", "均分到", "平分为", "等分成"))


@dataclass(frozen=True)
class Cell:
    prefix: str
    amount: int | None
    unit: str
    name: str


def _cell(part: str) -> Cell | None:
    part = part.strip(" ")
    found = list(_NUM.finditer(part))
    if len(found) != 1:
        return None
    idx = found[0].start()
    m = _HEAD.fullmatch(part[idx:])
    if not m or _SYNTAX.search(m["name"]):
        return None
    # A second counter without a numeric head is not a second object proof.
    if m["name"] and m["name"][0] in _U + _G:
        return None
    value = int(m["n"]) if m["n"].isascii() else None
    return Cell(part[:idx].rstrip(" "), value, m["u"], m["name"])


def _same(anchor: Cell, *others: Cell) -> bool:
    # An opaque label needs an independent echo. A one-off residual might
    # instead be a state modifier, a second action or an instruction.
    if anchor.name and not any(x.name == anchor.name for x in others):
        return False
    return all(x.unit == anchor.unit and x.name in ("", anchor.name) for x in others)


def _rate(cell: Cell, group: Cell) -> bool:
    return (
        not group.name
        and group.unit in _G
        and group.unit != cell.unit
        and cell.prefix.startswith("每" + group.unit)
        and cell.prefix[2:]
        in ("", "有", "装", "装有", "含", "放", "放有", "分得", "分到", "能分到")
    )


def _solve(a: Cell, b: Cell, q: Cell) -> int | None:
    x, y = a.amount, b.amount
    if x is None or y is None or q.amount is not None or q.unit not in _U:
        return None
    ask = q.prefix.removeprefix("现在")
    if ask in _TOTAL:
        # G x (U/G) and (U/G) x G are the same proof.
        for group, rate in ((a, b), (b, a)):
            if group.prefix in _START and _rate(rate, group) and _same(rate, q):
                return x * y if max(x, y) <= 99 else None
    if a.prefix not in _START:
        return None
    if b.prefix in _SPLIT and _rate(q, b) and _same(a, q):
        return x // y if x % y == 0 else None
    if not _same(a, b, q):
        return None
    verb = b.prefix.removeprefix("又").removesuffix("了")
    if verb in _ADD and ask in _TOTAL | _NEUTRAL:
        return x + y
    if verb in _SUB and ask in _LEFT | _NEUTRAL:
        return x - y
    return None


def shape_proof(request: ModelRequest, *, bound_task: str | None = None) -> Attestation | None:
    if (
        not request.user_task_span
        or tuple(m.role for m in request.messages) != ("system", "user")
        or request.prefer_balanced_text
        or request.preserve_high_effort
    ):
        return None
    raw = request.messages[-1].content
    if type(raw) is not str:
        return None
    task = raw[slice(*request.user_task_span)]
    if (
        len(task) > 96
        or not task.isprintable()
        or (bound_task is not None and type(bound_task) is not str)
        or task != (raw if bound_task is None else bound_task)
        or raw.count(task) != 1
    ):
        return None
    text = task.strip(" ").translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    if text.endswith(("?", "？", "。")):
        text = text[:-1]
    parts = _SEP.split(text)
    if len(parts) != 3:
        return None
    a, b, q = map(_cell, parts)
    if a is None or b is None or q is None:
        return None
    value = _solve(a, b, q)
    if value is None or not 0 <= value <= 999:
        return None
    return Attestation(request, Calculation("dimension", Fraction(value), q.unit, False))
