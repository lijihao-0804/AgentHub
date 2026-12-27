"""Optional admission proof for a single small operation.

No general language inference. A match only selects a provider reasoning mode.
It never supplies a tool argument, authorizes an action or rewrites the answer.
"""

import re
from fractions import Fraction

from packages.model_gateway.contracts import ModelRequest
from packages.model_gateway.night_exact import Attestation, Calculation

_COUNT = r"[1-9][0-9]{0,2}"
_UNIT = r"件|枚|张|个|箱|本|份|笔|单|人|台|组|辆|包|支|瓶|块|条|套|盒|册"
_TOTAL = r"(?:现在|目前)?(?:共有|一共有|合计|总计|一共)多少(?P=u)[?？]"
_ANSWER = re.compile(r"(?:请)?(?:仅|只)(?:输出|返回|给出)(?:数字|整数|结果)[。]?$")
# Subject, units, and operation are bound by the complete clause. Never use
# a numeric substring, or carry an antecedent between turns.
_CHANGE = re.compile(
    r"(?P<place>仓库|仓内|库房|库存|箱内|车间|货架上|店里|书架上|盒中)?"
    rf"(?:原有|已有|原本有|起初有)(?P<a>{_COUNT})(?P<u>{_UNIT})"
    rf"[,，](?:又|再|随后)?(?P<op>入库|增加|新增|放入|添入|加入|补入)(?P<b>{_COUNT})(?P=u)"
    r"[,，]" + _TOTAL
)
_GROUP = re.compile(
    rf"每(?P<container>箱|包|盒|组|排|袋|套)(?P<a>{_COUNT})(?P<u>{_UNIT})"
    rf"[，,](?P<op>收到|安排|共有|购入|运来|备有)(?P<b>{_COUNT})(?P=container)[，,]" + _TOTAL
)
_PURE = re.compile(
    rf"(?:请)?(?:计算|求值|算一下|计算一下)[：: ]?(?P<a>{_COUNT})"
    rf" *(?P<op>[+＋×÷]) *(?P<b>{_COUNT})[。?？]?"
)


_EXPLICIT = re.compile(
    rf"(?P<noun>[\u4e00-\u9fff]{{2,14}})(?:总数|总量|总和)(?:为|等于|是)"
    rf"(?P<a>{_COUNT})[+＋](?P<b>{_COUNT})[,，](?:合计|总计|一共)多少[?？]"
)
_UNCLEAR = re.compile(
    r"不|没|若|假|或|可能|约|据说|预计|之前|据称|似乎|也许|含税|金额|费用|成本|扣|折|息|率|平均|"
    r"付款|转账|支付|存款|购入|退款|报价|美元|价格|元|损耗|分摊|折算|费用|除外|例外|审批|同意|发生|预估|不同|换算|要约|块|账|今天|当天|每日|往日|去年|明日|昨日|本月|上月|今年|明年|昨天|明天"
)


def exact_count(request: ModelRequest) -> Attestation | None:
    """A trusted task span is necessary. Compare against the original request."""
    if (
        not request.user_task_span
        or tuple(m.role for m in request.messages) != ("system", "user")
        or request.preserve_high_effort
        or request.prefer_balanced_text
    ):
        return None
    content = request.messages[-1].content
    start, end = request.user_task_span
    if not content or not (0 <= start < end <= len(content) and end - start <= 96):
        return None
    text = content[start:end]
    if not text.isprintable():
        return None
    core = _ANSWER.sub("", text)
    unit = ""
    if m := _CHANGE.fullmatch(core):
        op, unit = "+", m["u"]
        # A transfer into the warehouse does not resolve a shelf-level stock count.
        if unit in {"人", "笔", "单", "组", "块"}:
            return None
        if m["op"] == "入库" and m["place"] not in {None, "库存", "库房", "仓内", "仓库"}:
            return None
    elif m := _GROUP.fullmatch(core):
        op, unit = "×", m["u"]
        if unit == "人":
            if m["container"] not in {"组", "排"} or m["op"] not in {"安排", "共有"}:
                return None
        elif unit not in {"件", "枚", "张", "个", "本", "份", "支", "瓶", "条", "册"}:
            return None
    elif m := _EXPLICIT.fullmatch(core):
        if _UNCLEAR.search(m["noun"]):
            return None
        op = "+"
    elif m := _PURE.fullmatch(core):
        if text != core and not core.endswith(("。", "？", "?")):
            return None
        op = m["op"]
    else:
        return None
    a, b = int(m["a"]), int(m["b"])
    if op in ("+", "＋"):
        answer = a + b
    elif op == "×" and max(a, b) <= 99:
        answer = a * b
    elif op == "÷" and a % b == 0:
        answer = a // b
    else:
        return None
    if not 0 < answer <= 999:
        return None
    return Attestation(
        request,
        Calculation("dimension" if unit else "binary", Fraction(answer), unit, text != core),
    )
