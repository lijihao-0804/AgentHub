"""Narrow already licensed evidence using its disclosure context, never the vote."""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from unicodedata import normalize

from packages.core import project_oral_guard, project_oral_revision
from packages.core import project_oral_veto as veto

_WITHDRAW = re.compile(
    r"(?:禁止|别|不要|不得|不准|不许|不能|不允许|停止)(?:再|继续|拿来|拿去|用来|拿它|往下|用于|作|去|做){0,4}"
    r"(?:引[用述]|用作|使用|做面试|面试|提问|追问|问我|问答|当[成作]材料)"
    r"|(?:撤[回销]|取消|收回|终止).{0,8}(?:许可|授权|同意)"
    r"|(?:授权|使用许可)(?:已|已经|现已|现在|被|将被|正式|自动|全部|均|都|不再){0,3}"
    r"(?:收回|取消|撤[回销]|终止|失效|到期|过期|作废)(?!之?前|以前)"
    r"|(?:授权|使用许可).{0,6}(?:收回|取消|撤[回销]|终止)"
    # A denial may name the recipient before the action, or put a
    # demonstrative object between the verb and the forbidden use.
    r"|(?:拒绝|不再|不)(?:同意|准许|允许|授权|让)(?:你们?|您|平台|系统|助手)"
    r"(?:再|继续|继续拿|拿它|拿去|拿来|重复|接着|转){0,3}"
    r"(?:[使调引借转]?用|引述|追问|问答|提问|披露|转发|发送|分析|处理|读取)"
    r"|(?:禁[止用]|别|不要|不得|不准|不许|停止)(?:再|继续)?(?:拿|将|用|把|就|根据|基于)"
    r"[^，,；;。！？!?]{1,24}(?:引用|引述|提问|追问|问我|面试|问答|当[成作]材料)"
)

# Negative ownership and ordinary document handling are not individual achievement.
_CUSTODY = re.compile(
    r"(?:我|本人)(?:单独|独自|个人)(?=(?:另行|单独)?(?:保管|保存|存档|存|收存|归档|备份|留存|整理)"
    r"(?:了|着|一份|这份|那份|的|一张){0,3}(?:表|档|单据|记录|文件|底稿|副本))"
    r"|(?:不是|并非|不属于)我个人的?(?=[,;。]?(?:而?是|属于|归)(?:全|本|整|我们|咱们|团队))"
)


_GRANT_TERM = re.compile(r"撤[回销]|收回|终止|中止|取消|废止|作废|失效")
_GRANT_OBJECT = re.compile(r"授权|同意|许可|访[问阅]权|使用权|引用权")


# Cache only a deterministic lexical test during one synchronous selection.
# Never store grants, owners, identifiers or access decisions. A copied
# context must not retain text, or start collecting new material after exit.
_lexical: ContextVar[list[dict[str, bool]] | None] = ContextVar("project_lexical", default=None)


@contextmanager
def lexical_pass():
    local: list[dict[str, bool]] = [{}]
    token = _lexical.set(local)
    try:
        yield
    finally:
        local[0].clear()
        local.clear()
        _lexical.reset(token)


def withdrawn(text: str) -> bool:
    active = _lexical.get()
    cache = active[0] if active and type(text) is str and len(text) <= 1024 else None
    if cache is not None and text in cache:
        return cache[text]
    deny = veto.text_veto(text, _prior_veto) or project_oral_guard.withdrawn(text)
    if cache is not None and len(cache) < 16:
        cache[text] = deny
    return deny


def _prior_veto(text: str) -> bool:
    normalized = "".join(c for c in normalize("NFKC", text) if c.isprintable() and not c.isspace())
    if _WITHDRAW.search(normalized):
        return True
    # A long object phrase between the action and its object must not
    # turn a revocation into valid consent. Do not cross sentence boundaries.
    return any(
        _GRANT_TERM.search(clause) and _GRANT_OBJECT.search(clause)
        for clause in re.split(r"[。;!?]", normalized)
    )


def custody(text: str) -> str:
    return _CUSTODY.sub(lambda m: "。" * len(m[0]), text)


_BREAK = re.compile(r"[,;。!?\n]+")
_AXIS = re.compile(
    r"[东南西北左右上下内外前后][岸院区厂站仓馆场库线侧]|[早晚午夜][班场]|[甲乙丙丁][组队线站仓厂区]"
)
_OTHER = re.compile(
    r"(?:切[换到]|另(?:一个|一份|一张)|换(?:本|个|一)|第[二三四2-9]个).{0,5}(?:项目|任务|批次|单子|账|工单)"
    r"|(?:单号|项目|批次|场次|对象).{0,3}(?:不[同一]|变了|换了)|(?:举例|打个?比方|假设|例如)"
    r"|(?:合并|加在一起|混在一起|合在一起|一起算)|(?:翻到|拿错|串到|错拿).{1,12}(?:了|那|的)"
)
_OWNER = re.compile(
    r"(?:数据|统计|结果|记录|成果|这[批组份页行趟]|算的).{0,4}(?:来自|属于|归|是)(?!我们|咱们|本组|本队|本次|全组|团队)"
    r".{1,12}(?:厂|公司|平台|单位|机构|个人|自己的?|他[的们]|她[的们])"
    r"|(?:他们?|她们?)(?:在.{0,8})?的(?:项目|单|活|成绩|结果|数据)|私活"
    r"|(?:我[们方]?|本组|咱们)只(?:代|帮忙)(?:签|收|录|抄|转|存|传)"
)
_STANDARD = re.compile(
    r"(?:合同|招标|投标|预算|设计|指导|额定|标称|标定|规划|理想|参考|要求|考核|验收|保底|目标)"
    r"(?:的|时的|时|书上的)?(?:数值|线|值|标准|限额|门槛|红线|要求|上限|下限|参数|指标)"
    r"|(?:只是|才是|属于|这是|算是|说的|念的|读的|当作|当成|作为|的)(?:下.{0,3}的)?(?:目标|预算|承诺|约定|考核|预案|门槛|标准|要求)(?:值|而已|罢了|线)?$"
)
_INTENT = re.compile(
    r"(?:承诺|许诺|誓要|有望|争取|力求|期望|盼[望着]|打算|但愿|想要|预计|假定)"
    r"|(?:红线|门槛|达标线|控制线|硬要求)"
    r"|(?:才|就)(?:能|算|可以)(?:过关|合格|达标|通过|验收)"
    r"|(?:能接受|可接受|能容忍|允许)的?(?:上限|极限|最大|最低|最高)"
    r"|(?:写进|填入|照着|念的|读的).{0,6}(?:合同|标书|预算|方案|要求)"
    r"|(?:准备|需要|必须|应该|将要|还要|希望).{0,12}(?:到|达|降|升|控制|完成|达到)"
)
_NONFINAL = re.compile(
    r"(?:尚未|还没|没有|未曾)(?:开|完|收|交|验|停|结束|完工|结算|来)"
    r"|(?:还|仍)(?:在|往|没|封着|跑着|走着)(?:计|做|走|跑|作业|前|累|点|数|[着呢了]|$)"
    r"|(?:才|只|仅)(?:看|清|数|量|算|测|验|查|核|抽|覆盖)(?:了|到)?(?:头|第|前|一|这|那|车|半|部|局)"
    r"|(?:到一半|做了半|中途|联调|试制|试铺|试装|试跑|试算|排演|预估|抽测|抽查|局部)"
)
_NEGATED = re.compile(
    r"(?:别|不|没|未)(?:能|要|该|可|再|有)?(?:写进|计入|列入|纳入|算进|算数|采信|当真|认定|作数|作准|当成结果|作为结论)"
    r"|(?:占位|凑数|填充|演示用|当我没说|没说是|听岔|打架|两说|对不上|不一致|没确认|念串|串行了)"
    r"|(?:不|并非)(?:是|属)(?:我们|本次|本队|本组|这个|实际|实测|结果|结论)"
)
_CORRECTION = re.compile(
    r"(?:听|看|写|说|读|念|填|抄|报|算)(?:错|反|串)|口误|嘴瓢|划掉|删除|抹掉|作废|无效|不对|有误|更正|改口"
)
_FINAL = re.compile(
    r"实际|实测|最终|最后|终审|复测|验收结果|完工后|核定|核实|正式|结算|清点完|复核后"
)
_POINT_BACK = re.compile(
    r"^(?:刚才|刚刚|前面|上[条句次]|这[是行页个笔格份条]|那[是行页个笔格份条]|我把|别误会)"
)
_FUTURE = re.compile(r"以下|下(?:面|文|一行|一项)|后(?:面|续|边)|接下来|接着|往后")
_COLLECTIVE = re.compile(
    r"(?:刚才|前面|上面|以上|刚刚|这些|这[两三四几]项|这些数|前[两三四]条|全部|所有|两项)"
    r".{0,12}(?:都|全|一律|均|两条|两项|所有)"
)
_ORDINAL = re.compile(r"第([一二三四1-4])(?:个)?(?:数值|读数|指标|项目|项)")


def _names(text, fields):
    names = {j for j, f in enumerate(fields) if f in text}
    for digit in _ORDINAL.findall(text):
        names.add(int(digit) - 1 if digit.isdigit() else "一二三四".index(digit))
    return names


def completed(prefix: str, predicate: str) -> bool:
    """Directional predicate must have perfective aspect and a completed prior event."""
    if not re.fullmatch(r"(?:压|减|提|升|降|增|缩短|提高|降低)到了", predicate):
        return False
    lead = re.split(r"[;。!?\n]", prefix)[-1]
    return bool(
        re.search(r"(?:完|结束|完成|收尾|核算后|验收后|复测后),", lead)
        and not re.search(
            r"如果|要是|假如|等到|等.+完|预计|想象|预想|明天|尚未|计划|假设|一旦|希望", lead
        )
    )


def _scope(heading: str, text: str) -> bool:
    """Contrast the subject of an explicit measurement with the target's subject."""
    title = _BREAK.split(heading, 1)[0]
    if len(title) > 24 or re.search(r"\d", title):
        title = ""
    if _OTHER.search(text) or _OWNER.search(text):
        return False
    if title and re.search(r"(?:不是|并非|不属|不算|搁置|放下)(?:这次)?" + re.escape(title), text):
        return False
    for anchor in _AXIS.findall(title):
        for other in _AXIS.findall(text):
            if other[-1] == anchor[-1] and other not in title:
                return False
    # A shared activity suffix does not license an unrelated named project.
    if len(title) >= 4:
        for m in re.finditer(r"([\u4e00-\u9fff]{2})" + re.escape(title[-2:]), text):
            # A reporting verb or preposition followed by an exact
            # three-character object is not a different four-character name.
            # Keep contrasting prefixes and explicit owners significant.
            if title.endswith(m[0][1:]) and re.search(
                r"(?:从|拿|用|将|把|这份|这台|这套|这部|这架|这座|这条|了)$",
                text[: m.start() + 1],
            ):
                continue
            if m[0] not in title and m[1] not in {
                "团队",
                "本次",
                "这次",
                "我们",
                "本期",
                "本轮",
                "本场",
                "本批",
            }:
                return False
    return True


def _unsafe(heading: str, fragment: str) -> bool:
    fragment = re.sub(r"(?:并?没[有]?|未曾)(?:听岔|说错|读错|听错|报错)", "", fragment)
    # Negating the status of a target is not negating the observation.
    fragment = re.sub(
        r"(?:并非|不是|不属于|不算)(?:先前|原先|此前|合同|投标)?的?(?:承诺|目标|计划|假设|门槛|预算|预计值|额定值)(?:而已)?$",
        "",
        fragment,
    )
    if _NEGATED.search(fragment) or _STANDARD.search(fragment) or _INTENT.search(fragment):
        return True
    if re.search(
        r"(?:放回|排除|剔除|没采用|未使用|仅供参[考照]|仅作参[照考])", fragment
    ) and not re.search(r"\d|不是|不得|归属|只算|只看|只测|算的|测得|实测", fragment):
        return False
    if re.search(r"不是\s*$|并非\s*$", fragment):
        return True
    return not _scope(heading, fragment) or bool(_NONFINAL.search(fragment))


def _leading_risk(heading, lead):
    title = _BREAK.split(heading, 1)[0]
    own = set(_AXIS.findall(title))
    pieces = _BREAK.split(lead)
    for i, part in enumerate(pieces):
        if not _unsafe(heading, part):
            continue
        # Only resolve an explicit contrast in which the *other* subject is
        # negated and the very next assertion returns to the original scope.
        other = set(_AXIS.findall(part))
        if (
            i + 1 < len(pieces)
            and other
            and own.isdisjoint(other)
            and re.search(r"不是|并非|不属于", part)
            and own.intersection(_AXIS.findall(pieces[i + 1]))
            and not (_OWNER.search(part) or _INTENT.search(part))
        ):
            continue
        return True
    return False


# Attribution changes need a switch predicate or a contrasting referent,
# not a dictionary of locations or proper nouns.
_SWITCH = re.compile(
    r"(?:换成|转到|改看|换到|切到)(?!了?本|了?这)(?=.{1,14}(?:的|那[轮批场]))"
    r"|(?:聊|说|核|查|对|记|算)的(?:其实|原来|实际)?是.{1,12}(?:那[轮批场]|的)"
)
# Contradiction, incomplete coverage and rescission are directional.
_LIMIT = re.compile(
    r"(?:还|仍)(?:差|缺)(?!不多).{0,12}(?:关|步|没|未)"
    r"|(?:还|尚|都)?(?:没|未)(?:有)?(?:开始|动工|出发|出去|发放)(?!复核|复查|下一|下轮)"
    r"|(?:才|只|仅).{0,5}到第[一二三四五六七八九十0-9]"
    r"|(?:后面|后续|余下|剩下)还(?:有|剩)[一二两三四五六七八九十几0-9]"
    r"|(?:只|仅)(?:列|含|包含|涵盖).{1,10}(?:分到|负责|承担)"
    r"|(?:没|未)(?:有)?(?:算|计|包括)(?:我|我们|本).{0,4}(?:部分|半)"
)
_DISPUTE = re.compile(
    r"(?:随口|随便|临时).{0,4}(?:编|凑|猜)|各(?:执|持).{1,4}(?:词|说法|意见)|(?:先|还)悬着"
    r"|白(?:称|量|测|数|算|跑)(?:了|$)|(?:拿|用|找)错(?:了)?(?:表|单|记录|底稿)"
    r"|(?:合同|考核|约定).{0,8}(?:线|条款)$|(?:是|为|的).{1,8}(?:触发线|条款)$"
)
_RETRACT = re.compile(
    r"(?:这|那|该|上)(?:个|一)?(?:数|笔|条|值|读数|说法|话)[^不没未]{0,4}(?:收回|撤回)"
    r"|^(?:请|先|把它)?划去[了吧]?$|(?:核|查|翻|看).{1,10}才对$"
)


def _disputed(c):
    return bool(
        _DISPUTE.search(c)
        and not re.search(r"(?:不是|并非|没|未|没有)(?:在|靠)?(?:随|临时|白|拿错|用错|找错)", c)
    )


def _shift(heading, clause, fields):
    title = _BREAK.split(heading, 1)[0]
    if len(title) < 2 or re.search(r"不是|并非|没有|并未|没换|未换", clause):
        return False
    switch = _SWITCH.search(clause)
    if not switch:
        return False
    subject = switch[0]

    return (
        title[:2] not in clause[switch.start() :]
        and not any(clause[switch.end() :].startswith(f) for f in fields)
        and not re.search(r"(?:本|这)[次轮场批组队]", subject)
    )


# The vote supplies offsets only. Local evidence can be defeated by the
# surrounding statement, even after the sentence containing the number.
_DISAVOW = re.compile(
    r"(?:否认|否决|不认同|不承认|不认可|不能确认|不予确认|不敢肯定|不作保证|无法证实|没有依据|缺乏依据)"
    r"|(?:根本|完全|从|压根|绝|也|并)(?:没有|没|未|不)(?:给出|见到|报|说|查|核|认|确认|承认|证实|测|做完|知道)"
    r"|(?:数据|数字|取值|来源|依据|出处|凭据|结论)(?:还|仍)?(?:不明|不清|不足|不全|存疑|未知|空白)"
    r"|(?:无人|没人|没有人)(?:能|可以)?(?:证明|核对|确认|知道|追溯)"
)
_OPEN_RESULT = re.compile(
    r"(?:还|尚|仍|都|也|始终)?(?:没|未)(?:有|能|曾)?(?:到手|轮到|发来|拿到|查到|收到|检|看|开|得出|统计|导出|出齐|汇总|上报|完成|回来|验|确定|结[算束]|完)"
    r"|(?:缺|缺少|拿不出|找不到|尚无)(?:可靠的?)?(?:证明|凭据|记录|报告|日志|结果|原件|依据|明细|数据|签字)"
    r"|(?:仍|还)(?:在|正|得|要|有待)(?![约于有]|完成后|确认后|合格范围|预算|预期|[0-9])"
    r"|(?:空着|没填|不详|不确定|看不清|没拿到|说不准|未出炉|待确认|待补)"
)
_IN_PROGRESS = re.compile(
    r"(?:才|只|仅|刚).{0,10}(?:半程|半个|一半|一部分|半截|一批|个别|局部|部分)"
    r"|(?:一半|前半|后半|刚开始|尚在|还在|仍在|正在)(?:进行|走|做|检|跑|处理|作业|统计|整理)"
    r"|(?:才|只|仅).{0,5}(?:测|查|核|检查|清点|试|做|拿到).{1,14}(?:一[段批次侧部分排组]|样本|部分|局部)"
)
_RELAY = re.compile(
    r"(?:听说|据说|转述|传话|传言|传闻|转载|道听途说|转达|有人说|据传|猜想|推断|可能是)"
    r"|(?:群|网上|外面|内部|同事)(?:里|中|有人)?(?:传|说|提到)"
)
_VERIFIED = re.compile(
    r"(?:我|本人|当场|随后|重新|亲自|逐项|现场|事后|最终|复查|复核).{0,10}(?:核[实验对定查]|查[实过完了]|查证|确认|验[收证]|测[得完]|看过|翻过|清点|对照|比对|复算)"
    r"|(?:核|对照|查验|核算|清点)(?:完|对完|过|实后|无误)|(?:记录|清单|台账|原件)一致"
)
_REDIRECT = re.compile(
    r"(?:转(?:去|到|向)|改[追做查去为]|换[成到去]|调(?:去|到)|轮到|接着说|接着是|说的(?:全|都)?是)"
)
# Complementary parts, a pending activity and no statement covering
# the entire population leave an aggregate unproven.
_SIDES = ("上下", "前后", "左右", "内外", "东西", "南北", "早晚", "首尾")
_TOTAL = re.compile(
    r"(?:全部|所有|整个|全体|整批|双方|两边|两侧|都|合计|合起来|一起)(?:已|都|也|一并|重新)?(?:核|查|验|算|检查|测|统计|记录|计入|完成|为|是|涵盖|纳入|计)"
)
_PENDING_PART = re.compile(r"(?:等|待|还|正|再|尚|仍|暂|未|没)")


def _unfinished_parts(parts: list[str]) -> bool:
    text = "，".join(parts)
    if not _PENDING_PART.search(text) or _TOTAL.search(text):
        return False
    # A locative pair must share the same noun. Character co-occurrence alone
    # cannot create a pair (e.g. a clock reading and a process description).
    for first, second in _SIDES:
        for noun in re.findall(first + r"([\u4e00-\u9fff])", text):
            if second + noun in text:
                return True
    return False


_SETTLE = re.compile(r"^(?:而?是|现在|其实|不过|但是|改为|更正|纠正|改成|修正|应该|后来|最终|重新)")


def _qualification(lead: str, tail: str, field: str, fields: list[str]) -> bool:
    """A competing or incomplete account cannot attest an individual value.

    Bound the review to this field. Stop at a new named measurement and
    permit an independently checked replacement to close earlier doubts.
    Never infer a positive result from the absence of a veto.
    """
    before = _BREAK.split(lead)
    after = []
    for clause in _BREAK.split(tail):
        if any(f != field and f in clause for f in fields):
            break
        after.append(clause)
    if _VERIFIED.search(before[-1]) or _SETTLE.match(before[-1]):
        before = before[-1:]
    pieces = before + after
    if _unfinished_parts(pieces):
        return True
    if any(_OPEN_RESULT.search(c) or _IN_PROGRESS.search(c) for c in pieces):
        return True
    for c in pieces:
        if _DISAVOW.search(c) and not (re.search(r"(?:否认|否决)的是", c) and field not in c):
            return True
    return any(_RELAY.search(c) or _REDIRECT.search(c) for c in pieces) and not any(
        _VERIFIED.search(c) for c in pieces
    )


def screen_anchors(heading, notes, metrics, literals, anchors):
    """Never add a link. Resolve direction of qualifications before comparing values."""
    allowed = set(anchors)
    if not allowed:
        return frozenset()
    fields = [m.field for m in metrics]
    # A preamble can govern all subsequent readings. Isolate it from the target predicates.
    parts = _BREAK.split(heading)
    inherited = any(
        _unsafe(heading, c)
        for c in parts
        if not (
            c == parts[0]
            and re.fullmatch(r"[一-鿿]{2,16}抽测", c)
            and not (_OWNER.search(c) or _FUTURE.search(c) or _NONFINAL.search(c[:-2]))
        )
        and not any(f in c for f in fields)
        and (_FUTURE.search(c) or _OWNER.search(c) or _NONFINAL.search(c))
    )
    # A qualification after the last number can point back to an earlier
    # metric or to multiple readings, even in a single source.
    for note_id, note in enumerate(notes):
        end = max((r.end for r in literals if r.note == note_id), default=0)
        suffix = note[end:].strip(" ,;。!?")
        named = _names(suffix, fields)
        group = _COLLECTIVE.search(suffix)
        page = re.search(r"^(?:这|该)(?:一)?(?:页|份|张表|张单|份记录)", suffix)
        if _FUTURE.search(suffix) or not (group or named or page):
            continue
        if _CORRECTION.search(suffix) or any(_unsafe(heading, c) for c in _BREAK.split(suffix)):
            if group:
                allowed = {k for k in allowed if k[0] > note_id}
            elif named:
                allowed = {k for k in allowed if k[0] > note_id or k[2] not in named}
            elif page:
                page_id = note_id if end else note_id - 1
                allowed = {k for k in allowed if k[0] != page_id}
    ordered = sorted((ref.note, ref.start, ref.end) for ref in literals)
    for i, (n, start, end) in enumerate(ordered):
        keys = {k for k in allowed if k[:2] == (n, start)}
        if not keys:
            continue
        prev = ordered[i - 1] if i else None
        nxt = ordered[i + 1] if i + 1 < len(ordered) else None
        line = notes[n]
        lead = line[prev[2] if prev and prev[0] == n else 0 : start]
        tail = line[end : nxt[1] if nxt and nxt[0] == n else None]
        # A standalone frame can introduce the next reading or disown the last.
        for prior in notes[prev[0] + 1 if prev else 0 : n]:
            if _FUTURE.search(prior) or not _POINT_BACK.search(prior):
                lead = prior + "。" + lead
        if not nxt or nxt[0] > n:
            for note in notes[n + 1 : nxt[0] if nxt else len(notes)]:
                if _names(note, fields) and not _COLLECTIVE.search(note):
                    continue
                if (
                    _POINT_BACK.search(note)
                    or _CORRECTION.search(note)
                    or _NEGATED.search(note)
                    or any(
                        _shift(heading, x, fields) or _disputed(x) or _RETRACT.search(x)
                        for x in _BREAK.split(note)
                    )
                ):
                    tail += "。" + note
            if nxt and _CORRECTION.search(notes[nxt[0]][: nxt[1]]):
                tail += "。" + notes[nxt[0]][: nxt[1]]
        clauses = _BREAK.split(lead)
        switched = any(_shift(heading, x, fields) for x in clauses)
        if len(clauses) > 1 and re.match(r"(?:那里|那边|该处)", clauses[-1]):
            prior = clauses[-2]
            switched |= bool(re.search(r".{2,}是.{2,}$", prior) and heading[:2] not in prior)
        invalid = switched or any(_LIMIT.search(x) or _disputed(x) for x in clauses)
        invalid |= inherited or tail.startswith("?") or _leading_risk(heading, lead)
        if prev and prev[0] == n and _CORRECTION.search(lead):
            # A replacement requires independent confirmation, not just adjacency.
            target = next((f for f in fields if f in lead), None)
            if target is None and not _FINAL.search(lead):
                invalid = True
        for c in _BREAK.split(tail):
            if not c:
                continue
            if any(
                len(f) > 2
                and not any(fields[k[2]].startswith(f[:2]) for k in keys)
                and re.match(re.escape(f[:2]) + r"(?:那边|这边|方面|部分)", c)
                for f in fields
            ):
                break
            named = _names(c, fields)
            if named and not any(j in named for _, _, j in keys):
                break
            if _LIMIT.search(c):
                invalid = True
            if _FUTURE.search(c):
                break
            if re.search(r"中途.{1,12}算在.{1,12}(?:里|内)$", c) and not re.search(r"不|没|未", c):
                c = c.replace("中途", "")
            if _RETRACT.search(c) or _disputed(c) or _shift(heading, c, fields):
                invalid = True
            if _CORRECTION.search(c) or _unsafe(heading, c):
                invalid = True
        if invalid:
            allowed.difference_update(keys)
        else:
            for key in keys:
                if _qualification(lead, tail, fields[key[2]], fields):
                    allowed.discard(key)
    safe = veto.narrow(notes, fields, literals, allowed)
    safe = project_oral_guard.narrow(heading, notes, tuple(fields), literals, safe)
    return project_oral_revision.retire(notes, tuple(fields), literals, safe)
