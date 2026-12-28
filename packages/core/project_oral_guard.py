"""Additional denials for spoken evidence. Never grants consent or creates a link."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from unicodedata import normalize

if TYPE_CHECKING:
    from packages.core.project_binding import Position

Anchor = tuple[int, int, int]


def _fold(text: str) -> str:
    return "".join(c for c in normalize("NFKC", text) if c.isprintable() and not c.isspace())


# Match instructions, not a description of the feature, an example or a question.
_OBJECT = (
    r"(?:这|那|该|本|上述|以上|我的|这些|那些|刚才的|本次的?)?"
    r"(?:一?[份段批条组页个项])?"
    r"(?:材料|记录|口述|原文|资料|文档|内容|数据|信息|数字|读数|报告"
    r"|文件|文本|发言|对话|话|它们|它)"
)
_RECIPIENT = (
    r"(?:任何|其他|别的|外部|第三方|外面的|这个|那个|任何一个|大|语言|AI){0,3}"
    r"(?:模型|平台|系统|服务商|助手|工具|服务器|接口|网站|公司|人|团队|机构"
    r"|应用|程序|AI|LLM)|第三方|外界|别人|他人|外面|公网|云端"
)
_STOP = (
    r"(?:别|不要|勿|严禁|禁止|不得|不准|不许|不能|不允许|不可以|停止"
    r"|暂停|拒绝|不再同意|不同意|不授权)"
)
_SEND = (
    r"(?:发送|转发|转交|发|提交|上传|交|传|分享|透露|提供|披露|推送|投喂|喂|送|传送)?(?:给|至|到)"
)
_EXPORT = (
    r"(?:外[传发泄]|发出去|发出|传出去|公开|上传|转发|转交|传播"
    r"|分享|披露|发送|传出|对外提供|对外传送)"
)
_COMMAND = re.compile(
    rf"^(?:(?:我|本人|现在|从现在起|即刻|立即|请|麻烦|务必|请你们?|你们?|请您|请帮我|还请|以后|先|另外|也|就|都|一律|千万|再也|绝对|明确|要求|希望)|{_OBJECT}){{0,6}}"
    rf"(?:"
    rf"(?:停用|禁用|封存)(?:掉)?{_OBJECT}|(?:把|将)?{_OBJECT}(?:立即|马上|从现在起)?(?:停用|禁用|封存)"
    rf"|{_STOP}(?:再|继续|向外|对外|公开地|擅自|往外|将来|你们?){{0,3}}"
    rf"(?:(?:把|将|拿)?{_OBJECT})?(?:再|继续|往外|对外)?"
    rf"(?:{_EXPORT}(?:{_OBJECT})?|{_SEND}(?:{_RECIPIENT})(?:{_OBJECT})?(?:使用|处理|分析|读取|训练|看)?"
    rf"|(?:向|给|对)(?:{_RECIPIENT})(?:提供|发送|转发|上传|分享|披露|传送|提交)(?:{_OBJECT})?"
    rf"|(?:使用|引用|读取|处理|分析|用于训练|拿去训练)(?:{_OBJECT})?)"
    rf")(?:了|吧|啊|哈|呀|谢谢|了吧)?$",
    re.I,
)


def withdrawn(text: str) -> bool:
    """Incremental veto only. False says nothing about an existing grant."""
    for sentence in re.split(r"[。；;！!\n]", text):
        for part in re.split(r"(?<=\?)|(?<=？)", sentence):
            part = _fold(part)
            # A question may coexist with a separate, explicit instruction.
            # Keep conditional examples as such; do not erase a later command.
            if any(
                _COMMAND.fullmatch(c.removeprefix("不过").removeprefix("但是"))
                for c in part.split(",")[1:]
                if c.startswith(("但是", "不过", "另外", "请", "我要求", "同时"))
            ):
                return True
            if re.match(
                r"^(?:能不能|帮我查|请解释|我想咨询|我只是咨询|请问|如何|怎么|我想问|想了解|想知道|咨询|如果|假如|例如|比如|是否|能否|可否)",
                part,
            ):
                continue
            if re.search(
                r"(?:会怎样|会如何|是什么意思|是指什么|有什么影响|怎么操作|怎么做|可以吗|行吗|对吗)[?]?$",
                part,
            ):
                continue
            if any(_COMMAND.fullmatch(c) for c in part.split(",") if c):
                return True
    return False


# Compare only explicit, comparable dimensions. A presence/absence mismatch
# alone is not evidence of a different population.
_AXES = (
    r"上午|下午|中午|晚上|凌晨|早晨|傍晚",
    r"周[一二三四五六日]|星期[一二三四五六日]",
    r"[本上下]周|这周",
    r"[本上下]月|这个月",
    r"[本上下]季度",
    r"昨天|今天|明天",
    r"去年|今年|明年",
    r"线[上下]",
    r"(?:成人|儿童|青少年|老年|少年|青年|幼儿|学生|教师|专业|业余|男子|女子|新手|公开)组",
    r"(?:首|次|第[一二三四五六七八九十0-9]+)场",
    r"(?:首|次|第[一二三四五六七八九十0-9]+)批",
    r"(?:正式生产|生产|仿真|模拟|测试|预发|开发)环境",
)
_LOCATION = re.compile(r"([东西南北甲乙丙丁ABCD])([岸院区厂站仓馆场库线侧组队班厅店点])")
_NAMED = re.compile(
    r"(直播间|会议室|展厅|仓库|站点|门店|园区|厂区|场馆|车间|组别|批次|项目|产线|渠道|班次)([甲乙丙丁ABCD])"
)
_AXIS = tuple(re.compile(x) for x in _AXES)
_ALIAS = {
    "这周": "本周",
    "这个月": "本月",
    "首场": "第一场",
    "次场": "第二场",
    "首批": "第一批",
    "次批": "第二批",
    "正式生产环境": "生产环境",
}
_NEGATIVE = re.compile(r"(?:不含|排除|剔除|不包括|不是|并非|不计|未计入|不算|不看|而非|非)$")


def _scope(text: str) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for i, pattern in enumerate((*_AXIS, _LOCATION, _NAMED)):
        for m in pattern.finditer(text):
            if _NEGATIVE.search(text[: m.start()]):
                continue
            value = m[0]
            if pattern is _LOCATION:
                key, value = m[2], m[1]
            elif pattern is _NAMED:
                key, value = m[1], m[2]
            else:
                key = str(i)
                value = re.sub(
                    r"^第([1-9])(?=[场批]$)",
                    lambda m: "第" + "一二三四五六七八九"[int(m[1]) - 1],
                    value.replace("星期", "周"),
                )
            found.setdefault(key, set()).add(_ALIAS.get(value, value))
    return found


# Whole-record disclaimers must also retire earlier numbers. A named
# correction is left to the field-specific replacement policy.
_DISCLAIMER = re.compile(
    r"^(?:说明一下|补充说明|但|不过|其实|注意|说明|补充|声明|提醒|备注)[:：]?"
    r"|^[:：]"
)
_SUBJECT = (
    r"(?:以上|上述|刚才|前面|上面|刚刚|这些|这几项|这[两二三四234]项|[两二三四234]项"
    r"|这组|这一组|这批|这份|这条|这页|这些数|这|那|全体|所有|全部)"
)
_INVALID = re.compile(
    rf"(?:{_SUBJECT}(?:的)?(?:[两二三四234]个|[两二三四234]项)?(?:数字|数据|读数|结果|统计|数值|指标|记录|数|值|报告)?)?"
    r"(?:全部|全都|均|全|都|一律|统统|其实|只是|仅是|仅为|只|仍|尚|已|已经){0,4}"
    r"(?:(?:为|是|属于|来自|取自|使用的?是)?(?:模拟|仿真|演练|预演|演示|彩排|测试用|假设|虚构|示例|样例|占位|估算|预估)(?:用的?|的)?(?:值|数字|数据|读数|记录|结果|样本|数值)?"
    r"|(?:不是|并非|不属于|不算|不代表)(?:本次|这次|当次|本轮|本批|本期|本场|当前|正式|实际|最终|验收|实测)(?:的)?(?:实测|验收|实际|正式)?(?:结果|成绩|数值|读数|数据|记录|数字|统计)?"
    r"|(?:不计入|不纳入|不得计入)(?:本次|本轮|正式)?(?:验收|考核|统计|结果)"
    r"|(?:失效|无效|作废|填反|报错|未核准|没核准|待核实|未生效))(?:了|的)?"
)


def _invalid(clause: str) -> bool:
    clause = _DISCLAIMER.sub("", clause)
    if re.fullmatch(r"(?:已|已经)?(?:无效|作废|失效|填反|报错)了?", clause):
        return False
    return bool(_INVALID.fullmatch(clause))


def narrow(
    heading: str,
    notes: tuple[str, ...],
    fields: tuple[str, ...],
    refs: tuple[Position, ...],
    anchors: frozenset[Anchor],
) -> frozenset[Anchor]:
    """Filter only links already licensed by the caller, using original offsets."""
    keep = set(anchors)
    if not keep:
        return frozenset()
    goal = _scope(_fold(heading))
    previous: set[Anchor] = set()
    history: set[Anchor] = set()
    for i, note in enumerate(notes):
        points = sorted({(r.start, r.end) for r in refs if r.note == i})
        current = {k for k in keep if k[0] == i}
        if not points:
            for clause in re.split(r"[，,。;；!！\n]", note):
                folded = _fold(clause)
                if _invalid(folded):
                    # A detached "all of the above" can cover several notes.
                    broad = re.match(r"(?:以上|上述|前面|上面|所有|全部)", folded)
                    keep.difference_update(history if broad else previous)
            continue
        context = {}
        last = 0
        for start, end in points:
            # Normalize slices only after resolving the original Position.
            lead = _fold(note[last:start])
            context.update(_scope(lead))
            for key in current:
                if key[1] != start:
                    continue
                field_axes = _scope(_fold(fields[key[2]]))
                if any(
                    len(expected) == 1
                    and axis in context
                    and expected.isdisjoint(context[axis])
                    and axis not in field_axes
                    for axis, expected in goal.items()
                ):
                    keep.discard(key)
            last = end
        tail = note[last:]
        if any(_invalid(_fold(c)) for c in re.split(r"[，,。;；!！\n]", tail)):
            keep.difference_update(current)
        previous = current
        history.update(current)
    return frozenset(keep)
