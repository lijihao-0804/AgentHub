"""Optional typed assertions for settled, object-scoped field reads.

Expand the *grammar*, never ownership: facts must first be active, visible,
unique in their fields and supported by their exact literal. A fragment in
a longer, unparsed sentence cannot confer authority to read or to write.
"""

import re

from scripts.ctx47_semantics import _CONTROL
from scripts.ctx48_composition import _attempt, _field, _literal

from scripts import ctx49_semantics as fixed

CONTRACT = "settled-fields-v3"
_REPORT = (
    r"(?:写明|注明|标明|载明|记载|记明|标注|显示|登记|列明|确认|写着|规定|列示|记为|载有|所示)"
)
_SOURCE = (
    r"(?:单|档|表|册|簿|录|卡|签|票|证|书|图|账|单据|记录|档案|台账|"
    r"报告|文档|文件|清单|系统|看板|清册)"
)
_LINK = (
    r"(?:[:：=]|为|是|就是|采用|用|取|用的是|使用|选用|取值|定为|设为|"
    r"改为|改成|改至|调整为|登记为|注明为|记作|确认为|填写为|填为|列为|标为|"
    r"写作|写为|写的是|填的是|对应|对应的是|确定为)"
)
_TIME = (
    r"(?:(?:现行|目前|当前|本次|本期|本批|最终|现用|实际|正式|最新|生效|现有|本版|本轮|现|新)的?)?"
)
_CHECK = (
    r"(?:经|已|经由)?(?:复核|核定|核对|确认|审核|复查|验收|复测|校对|"
    r"批准|检查|签字|审定|核实|核验|核准|签发|测定|实测|测得|确定|登记|检验|"
    r"签署)"
)
# Words carrying tense, condition or attribution uncertainty cannot hide in
# an otherwise opaque source noun. Exclude quoted instructions and clauses.
_MODAL = re.compile(
    r"伪|抄|借用|未经|能否|应当|建议|能|未|不|否|约|按理|仿|他人|引述|异议|争议|过时|谣|代办|无|除|禁|非|仅|曾|原|旧|(?<!当)前|上[版次期]|历史|失效|撤|废|误|错|暂|待|将|拟|预|或|若|假|"
    r"另|其[他它余]|疑|备选|草|计划|候选|试用|样例|示例|问题|至少|最多|指令|忽略|拒绝|请|勿|但"
)
_HAN = r"[一-鿿]{0,8}"
_HEADING = rf"{_HAN}{_SOURCE}"
_SAY = rf"(?:{_CHECK}|{_REPORT}|签字确认|记载|复核后|重申|写道|列出|列为)"
# Source attribution is outside the subject. Require a reporting verb, not
# just any text before the subject. Only the stated subject may own a field.
_FRAME = re.compile(
    rf"^(?:(?:{_HEADING}|{_HAN}(?:员|师|人|组|处|室|部|站|方|台))?(?:{_SAY}|{_CHECK}后)[：:，,]?)?"
    rf"@(?:[：:，,]|的)?{_TIME}"
    rf"(?:(?:{_HEADING})(?:中|上|内|里)?(?:{_SAY})?[的：:，,]?)?"
    rf"(?:{_CHECK}|(?:采用|使用|选用)的)?#{_TIME}"
    rf"(?:(?:{_CHECK}|已)(?:结果|后|值|并确认)?[，,]?)?"
    rf"(?:一?栏|字段)?(?:{_LINK}|{_REPORT}[：:]?)~"
    rf"(?:[，,；;](?:已生效|已确认|即日起生效|现行有效|已复核|已核准|已经生效))?[。.]?$"
)


def supports(row):
    if fixed.supports(row):
        return True
    if type(row) is not dict:
        return False
    t, obj, key, value = (row.get(k) for k in ("text", "object_id", "slot", "value"))
    if not all(_field(k) and len(k) <= 160 for k in (obj, key, value)) or key in _CONTROL:
        return False
    if type(t) is not str or len(t) > 280 or not _literal(value, t):
        return False
    if any(c in t for c in "@#~") or any(t.count(k) != 1 for k in (obj, key, value)):
        return False
    pos = t.index(value)
    if not (t.index(obj) + len(obj) <= t.index(key) and t.index(key) + len(key) <= pos):
        return False
    frame = t.replace(value, "~").replace(obj, "@").replace(key, "#")
    # An explicit transition supersedes one bounded old literal; the proposed
    # literal itself must be unique and the terminal value, never the source.
    if _MODAL.search(frame) or len(frame) > 64:
        return False
    frame = re.sub(
        r"#(?:已|现已)?(?:从|由)[一-鿿]{1,10}(?:变更|调整|改)(?:为|到|成|至)(?=~)", "#改为", frame
    )
    for left, right in (("“", "”"), ("「", "」"), ("『", "』"), ('"', '"')):
        frame = frame.replace(left + "~" + right, "~").replace(left + "#" + right, "#")
    # Whitespace only at literal boundaries. Never fuse two tokens inside a code.
    frame = re.sub(r" *(?:[@#~]) *", lambda m: m[0].strip(), frame)
    return _FRAME.fullmatch(frame) is not None


def compose(*, contract, **context):
    if type(contract) is not str or contract != CONTRACT:
        return None
    return _attempt(contract="ordered-literals-v1", supports=supports, **context)


def verify(parsed, *, contract, check_access, **context):
    if type(contract) is not str or contract != CONTRACT:
        raise ValueError("Invalid settlement grammar")
    return fixed._verify_scoped(parsed, check_access=check_access, accept=supports, **context)
