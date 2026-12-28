"""Veto-only checks for oral project evidence.

These checks only narrow candidate spans. Consent, origin and revision
are separately enforced by the caller and never inferred from a veto.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from typing import Protocol
from unicodedata import category, normalize


class Span(Protocol):
    @property
    def note(self) -> int: ...
    @property
    def start(self) -> int: ...
    @property
    def end(self) -> int: ...


Anchor = tuple[int, int, int]

# The folded text is only for refusal. Never reuse it to index a quotation.
_FOLD = str.maketrans(
    "權銷終許經歷問別繼續這個訪談項請試錄對資過沒說僅啟動讓應當與為復認據於廢單證實舊",
    "权销终许经历问别继续这个访谈项请试录对资过没说仅启动让应当与为复认据于废单证实旧",
)
_MODAL = r"(?:不再|不可|不能|不许|不准|不得|禁止|不要|别|拒绝|停止|无权)"
_NEGATED_GRANT = r"(?:没有人?|没|未|不再|不|拒绝)(?:再)?(?:同意|允许|许可|授权|准许|让)"
_DENIAL = rf"(?:{_NEGATED_GRANT}|{_MODAL})"
_ACTIVITY = r"(?:面试|访谈|提问|追问|问答|询问|问我|问|引用|引述|使用|调用|读取|发送|披露)"
_RECIPIENT = r"(?:你们?|您|平台|系统|助手)"
_DENIED_USE = re.compile(
    rf"{_DENIAL}(?:再|继续)?{_RECIPIENT}?"
    rf"(?:再|继续|用[于作来]|拿来|拿去|做|作为|进行|基于|拿|用|将|把){{0,4}}"
    rf"(?:[^,;。!?\n]{{0,20}}?(?:材料|口述|记录|数据|项目|经历|资料))?{_ACTIVITY}"
)
# A cited instruction can itself be withdrawn, even without a grant noun.
_VOID_INSTRUCTION = re.compile(
    rf"{_ACTIVITY}[^,;。!?]{{0,24}}(?:这|那|原|以上|前)(?:一)?(?:句|条|段|项)"
    r"(?:话|指令|请求|约定|要求)?(?:已|已经|现已|现在)?(?:失效|无效|作废|撤销|取消|不算)"
)
# A glyph fold must not newly veto an unambiguously negated, single event.
# Only affects the extra folded check, never the underlying rule or registry.
_NEGATED_EVENT = re.compile(
    r"(?:我|本人)?(?:未|没|没有|并未|不)(?:撤回|撤销|取消|收回)"
    r"(?:本次|这次|当前)?(?:面试|提问|追问)?(?:使用)?(?:许可|授权)[。!]?"
)
_GRANT = re.compile(r"授权|使用许可|面试许可|使用权|提问许可|引用权|访问权")
_UNRESOLVED = re.compile(
    r"是否|不确定|不能确定|不清楚|不明确|不明白|记不清|说不清|拿不准|未必|不一定|"
    r"不知道|没人授权|没有人授权|存疑|有没有|还算|曾经|曾撤|以前|之前|过去|否认|不同意|不允许|无效|不再|[?]"
)
# A question about editing a grant before expiry does not question whether
# the grant is valid. It never supplies permission or suppresses prior vetoes.
_GRANT_MANAGEMENT = re.compile(
    rf"(?:请问|想问|想知道)?(?:我|本人|我的|当前|这份)?(?:的)?(?:{_GRANT.pattern})"
    r"(?:有效期)?(?:到期|届满)(?:之|以)?前(?:我)?(?:能否|可否|是否可以|能|可以|可不可以)"
    r"(?:再|自行|手动)?(?:改|修改|调整|编辑|更新|变更|续期)(?:期限|时间|设置|有效期)?(?:吗|呢)?[?]?"
)
# A stop order can apply to the material itself, independently of a grant record.
_MATERIAL_STOP = re.compile(
    r"(?:叫停|停用|暂停|停止|禁止|中止)(?:向外|对外|公开|外部|继续|再次|一切|全部){0,3}"
    r"(?:[使调引转]用|分享|披露|提供|公开|传播|转交|转发|外传)"
    r"|(?:资料|材料|记录|数据|文档|授权|许可)(?:都|已|已经|被|现已|全部|一并|统统){0,3}"
    r"(?:撤了|撤回|撤销|收回|停用|禁用|封存|不许外传|禁止外传)"
)
_SPLIT = re.compile(r"[。;!\n]+")


def text_veto(text: str, previous: Callable[[str], bool]) -> bool:
    """Keep every existing veto; unknown consent is not an affirmative grant."""
    if not isinstance(text, str) or not text.strip():
        return True
    if previous(text):
        return True
    folded = "".join(
        c for c in normalize("NFKC", text).translate(_FOLD) if c.isprintable() and not c.isspace()
    )
    if not folded or (folded != text and not _NEGATED_EVENT.fullmatch(folded) and previous(folded)):
        return True
    for sentence in _SPLIT.split(folded):
        if any(p.search(sentence) for p in (_MATERIAL_STOP, _DENIED_USE, _VOID_INSTRUCTION)):
            return True
        if (
            _GRANT.search(sentence)
            and _UNRESOLVED.search(sentence)
            and not _GRANT_MANAGEMENT.fullmatch(sentence)
        ):
            return True
    return False


def require_original_unit(heading: str, start: int, stop: int, end: int, unit: str) -> None:
    """After the base span check, compare the *entire* unit at the numeric edge.

    Target units must be copied verbatim. Do not restrict result conversions.
    """
    if not (0 <= start < stop <= end <= len(heading)) or not unit:
        raise ValueError("target span")
    token = heading[start:stop]
    suffix = heading[stop:end].strip()
    for prefix, symbol in (("百分之", "%"), ("千分之", "‰")):
        if token.startswith(prefix):
            if unit != symbol or suffix:
                raise ValueError("prefixed unit")
            return
    if suffix != unit:
        raise ValueError("target unit")


# Only observation boundaries go through this filter. A target inequality
# is not evidence that the observed quantity itself was an exact reading.
_BOUND = re.compile(
    r"(?:约|大约|大概|近似|接近|将近|差不多|约等于|不等于|至少|至多|最多|最少|"
    r"(?:高|低|大|小|少|多)于|不超过|超过|不足|不满|正负|负)(?:为|是|有|了)?$"
)
_ROLE = re.compile(
    r"(?:念|读|报|说|抄|看|写)(?:的|成|错的)(?:是|了)?(?:行号|列号|序号|编号|单号|索引|代号)"
    r"|(?:正式|最终)?(?:数据|结果|计数|统计)(?:还|尚|仍)?(?:没|未)(?:有)?(?:出|得|确认|核实)"
)
# Do not let a subsequent model selection promote a partial or synthetic reading.
_UNREPRESENTATIVE = re.compile(
    r"(?:演习|演练|排练|模拟|仿真|试演|预演)(?:的|时|中|数值|结果|数据|记录|[,。;]|$)"
    r"|(?:分场|分组|局部|子集|分区|分段|小样)(?:页|数据|报表|记录|样本|结果)"
)
_DISOWN = re.compile(r"(?:不是|并非|不应为|达不到|没有达到|绝非|不能写成)$")
_CLAUSE = re.compile(r"[,;。!?\n]+")
_TRAIL = re.compile(r"^(?:左右|上下|以上|以下|以内|起步|有余|多一点|至|到\s*[0-9]|[~±—–-])")


def _unsafe(left: str, tail: str, field: str, fields: Sequence[str]) -> bool:
    left = normalize("NFKC", left).rstrip()
    if left and (category(left[-1]) == "Sm" or left[-1] in "-~±﹣" or _BOUND.search(left)):
        return True
    after = normalize("NFKC", tail).lstrip()
    if _DISOWN.search(left) or _UNREPRESENTATIVE.search(re.split(r"[;。!?\n]", left)[-1]):
        return True
    if _TRAIL.match(after):
        return True
    for part in _CLAUSE.split(after):
        # Inspect only text preceding the next explicitly named different field.
        limit = min((part.index(f) for f in fields if f != field and f in part), default=len(part))
        if _ROLE.search(part[:limit]) or _UNREPRESENTATIVE.search(part[:limit]):
            return True
        if limit != len(part):
            break
    return False


def narrow(
    notes: Sequence[str], fields: Sequence[str], literals: Iterable[Span], anchors: Iterable[Anchor]
) -> frozenset[Anchor]:
    """Subtract only. Never promote a competing anchor after losing a value."""
    original = frozenset(anchors)
    if not original:
        return original
    spans = sorted({(p.note, p.start, p.end) for p in literals})
    if any(not (0 <= n < len(notes) and 0 <= a < b <= len(notes[n])) for n, a, b in spans):
        return frozenset()
    lookup = {(n, a): i for i, (n, a, _) in enumerate(spans)}
    if len(lookup) != len(spans):
        return frozenset()
    retire = set()
    for n, a, j in original:
        if (n, a) not in lookup or not 0 <= j < len(fields):
            return frozenset()
        i = lookup[n, a]
        end = spans[i][2]
        nxt = spans[i + 1] if i + 1 < len(spans) else None
        if nxt and nxt[0] == n:
            tail = notes[n][end : nxt[1]]
        else:
            stop = nxt[0] if nxt else len(notes)
            tail = "。".join((notes[n][end:], *notes[n + 1 : stop]))
        if _unsafe(notes[n][:a], tail, fields[j], fields):
            retire.add(j)
    return frozenset(key for key in original if key[2] not in retire)
