"""C7: single bounded exact operation, no prompt changes or answer substitution."""

import re
from fractions import Fraction

from packages.model_gateway.contracts import ModelRequest
from packages.model_gateway.direct_quantity import exact_count
from packages.model_gateway.night_exact import Attestation, Calculation

_N = r"[1-9][0-9]{0,2}"
_COUNT = "件|枚|张|个|箱|本|份|台|辆|包|支|瓶|条|套|盒|册|袋|颗|只|根|把|双|枝|杯|罐"
_MEASURE = "毫米|厘米|千米|公里|米|毫升|升|千克|公斤|克"
_U = _MEASURE + "|" + _COUNT
# Counter-qualified concrete nouns only. Unknown objects never become a wildcard.
_ITEMS = {
    "本": "书 课本 笔记本 图书 杂志",
    "册": "图书 书",
    "个": "苹果 橙子 鸡蛋 梨 球 气球 玩具 零件",
    "件": "商品 货物 零件 衣服 产品",
    "支": "铅笔 钢笔 笔 圆珠笔",
    "张": "纸 卡片 桌子 票 照片",
    "瓶": "水 牛奶 饮料 矿泉水",
    "袋": "大米 面粉",
    "盒": "牛奶 饼干",
    "台": "机器 电脑 设备",
    "颗": "糖 珠子",
    "辆": "汽车 自行车",
    "枚": "邮票",
    "米": "绳子 布 电线",
    "千克": "大米 面粉 苹果",
    "公斤": "大米 面粉 苹果",
    "升": "水 牛奶",
}
_PREFIX = re.compile(r"(?:请)?(?:帮我)?(?:计算一下|计算|算一下|算出|求出|求值|求|算算)[:： ]?")
_RESULT = re.compile(
    r"[，,。?？](?:请)?(?:只|仅)(?:输出|返回|给出|给|答)(?:一个)?(?:数字|整数|结果|答案)[。]?$"
)
_BINARY = re.compile(
    rf"(?P<a>{_N}) *(?P<u>{_U})? *(?P<op>加上|加|减去|减|乘以|乘|除以|[+＋－−×*÷/-]) *"
    rf"(?P<b>{_N}) *(?P<v>{_U})?"
)
_QUESTION = re.compile(
    r"(?:等于多少|是多少|结果是多少|等于几|= *[?？]?|[=＝]多少)(?P<q>" + _U + r")?[?？。]?$"
)
_SUM = r"(?:一共|共有|一共有|合计|总计|共|总共|总共有|有)"
_REMAIN = r"(?:还剩下|还剩|剩下|剩余|还剩余|还有)"
_CHANGE = re.compile(
    r"(?P<loc>仓库|库房|库存|箱内|盒中|书架上|货架上|店里|桌上|篮子里)?"
    rf"(?:原来有|原有|已有|原本有|起初有|开始有|有)(?P<a>{_N})(?P<u>{_U})(?P<item>[\u4e00-\u9fff]{{0,4}})"
    r"[,，](?:又|再|随后)?(?P<op>增加|新增|放入|放进|添入|加入|补入|入库|买入|买来|买|收到|运来|"
    r"减少|取走|拿走|卖出|售出|用掉|消耗|送出|借出|出库|移走|取出|发出|吃掉)了?"
    rf"(?P<b>{_N})(?P=u)(?P=item)?[,，](?:现在|目前|最后)?"
    rf"(?P<ask>{_SUM}|{_REMAIN})(?:多少|几)(?P=u)(?P=item)?[?？。]?"
)
_GROUP = re.compile(
    rf"每(?P<box>箱|盒|袋|包|排|组|套|筐)(?:装有|装|有)?(?P<a>{_N})(?P<u>{_COUNT})"
    rf"(?P<item>[\u4e00-\u9fff]{{0,4}})[，,](?:共有|一共有|有|共|收到|运来|备有|买了)?"
    rf"(?P<b>{_N})(?P=box)[，,]?(?:{_SUM}|总计有)(?:多少|几)(?P=u)(?P=item)?[?？。]?"
)
_MINUS = frozenset("减少 取走 拿走 卖出 售出 用掉 消耗 送出 借出 出库 移走 取出 发出 吃掉".split())
_WIDTH = str.maketrans("０１２３４５６７８９＋－＝（）", "0123456789+-=()")


def _parse(task: str) -> Calculation | None:
    text = task.strip(" ").translate(_WIDTH)
    core = _RESULT.sub("", text)
    brief = text != core
    if m := _CHANGE.fullmatch(core):
        remove = m["op"] in _MINUS
        if remove != bool(re.fullmatch(_REMAIN, m["ask"])):
            return None
        if m["op"] in ("入库", "出库") and m["loc"] not in (None, "库存", "库房", "仓库"):
            return None
        if m["loc"] and m["op"] not in {
            "增加",
            "新增",
            "放入",
            "放进",
            "添入",
            "加入",
            "补入",
            "入库",
            "减少",
            "取走",
            "拿走",
            "移走",
            "取出",
            "出库",
        }:
            return None
        op, unit = ("-" if remove else "+"), m["u"]
    elif m := _GROUP.fullmatch(core):
        if m["box"] == m["u"]:
            return None
        op, unit = "*", m["u"]
    else:
        expr = _PREFIX.sub("", core, count=1).strip(" ")
        question = _QUESTION.search(expr)
        body = (
            expr[: question.start()]
            if question
            else expr.removesuffix("。").removesuffix("?").removesuffix("？")
        ).strip(" ")
        if body.startswith("(") and body.endswith(")"):
            body = body[1:-1].strip(" ")
        m = _BINARY.fullmatch(body)
        if not m:
            return None
        op = m["op"]
        op = {
            "加": "+",
            "加上": "+",
            "减去": "-",
            "减": "-",
            "−": "-",
            "乘以": "*",
            "乘": "*",
            "×": "*",
            "÷": "/",
            "除以": "/",
        }.get(op, op)
        unit = m["u"] or ""
        if op in "+-" and m["u"] != m["v"]:
            return None
        if op in "*/" and m["v"]:
            return None
        if question and question["q"] and question["q"] != unit:
            return None
        # A bare slash or hyphen can be a date, a range or a fraction.
        if m["op"] in ("/", "-") and not (question or _PREFIX.match(core)):
            return None
    if "item" in m.re.groupindex and m["item"] and m["item"] not in _ITEMS.get(unit, "").split():
        return None
    a, b = int(m["a"]), int(m["b"])
    if op == "*" and max(a, b) > 99:
        return None
    value = {"+": a + b, "-": a - b, "*": a * b, "/": a // b}[op]
    if not 0 <= value <= 999 or (op == "/" and a % b):
        return None
    return Calculation("dimension" if unit else "binary", Fraction(value), unit, brief)


def short_proof(request: ModelRequest, *, bound_task: str | None = None) -> Attestation | None:
    """bound_task is the complete server input before rendering, never an extracted substring."""
    if (
        not request.user_task_span
        or tuple(m.role for m in request.messages) != ("system", "user")
        or request.prefer_balanced_text
        or request.preserve_high_effort
    ):
        return None
    content = request.messages[-1].content
    if type(content) is not str or (bound_task is not None and type(bound_task) is not str):
        return None
    task = content[slice(*request.user_task_span)]
    if len(task) > 96 or not task.isprintable():
        return None
    if task != (content if bound_task is None else bound_task) or content.count(task) != 1:
        return None
    calculation = _parse(task)
    if calculation is None:
        return None
    # Legacy verifier may corroborate a proof but may never widen this grammar.
    legacy = exact_count(request)
    if legacy and (legacy.calculation.value, legacy.calculation.unit) != (
        calculation.value,
        calculation.unit,
    ):
        return None
    return Attestation(request, calculation)
