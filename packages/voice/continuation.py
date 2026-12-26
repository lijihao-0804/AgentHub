"""Explicit continuation of a single delivered, consented interview question."""

import re
import unicodedata
from dataclasses import dataclass

LIMIT = 601  # two 300-character transcripts and one sentence boundary
WAIT = "请接着说。"
DISCARD = "这段已取消，请重新回答本题。"
OVERFLOW = "这段太长，请重新简述本题的关键条件和结论。"
_SEP = " ,。.!?;:、"
_PAUSE = (
    r"(?:等一下|稍等|请稍等|先别(?:评价|打断|追问|换题|回答))?[,。! ]*"
    r"(?:我|这题我|这道题我|我的回答)(?:还|仍然|尚)?(?:没|没有|未)(?:有)?"
    r"(?:说|讲|答|回答|补充)(?:完|完毕|结束)(?:呢|啊|呀)?"
    r"(?:[,。! ]*(?:请)?(?:等一下|稍等|先别(?:评价|打断|追问|换题|回答)))?"
)
_AT_END = re.compile(rf"(?:^|[,。!;、 ]+|(?=我还没(?:说|讲|答|回答)完)){_PAUSE}$")
_AT_START = re.compile(rf"^{_PAUSE}(?:[,。!;、 ]+|$)")
_REPORTED = re.compile(r"(?:说|表示|不是|没说|原话是|提到|如果|以为|觉得|不是说)[,。!;、 ]*$")
_RESUME = re.compile(
    r"^(?:好的?[,。 ]*)?(?:那|接下来)?(?:我(?:来|要|想)?)?"
    r"(?:(?:接着|继续)(?:上(?:一题|一段|次)|这(?:一题|道题)|本题|同题|刚才(?:的回答|的话|的问题)?)?"
    r"(?:的)?(?:说|讲|回答|作答|补充|答)?(?:一下|下去|完|这题|本题|同题|这道题|刚才的问题)?|"
    r"补充(?:一下)?(?:刚才|这题|上一题)(?:的回答|的答案)?)"
    r"(?=$|[ ,。!:;、]|我|还有|另外|最后|然后|刚才|更正|实际|再补充)"
)
_CANCEL = re.compile(
    r"^(?:请|先|我想|我要)?(?:取消|撤回|作废|丢弃|不要保留|不算|忘掉)"
    r"(?:刚才|前面|这|上)?(?:一)?(?:段|部分|次|道题)?(?:的)?(?:续答|回答|作答|内容|补充)?(?:吧|了)?$"
)
_EMPTY = re.compile(
    r"^(?:我|暂时|还|先)*(?:没想好|不清楚|不知道|不确定|不回答|不说了|不答了|不会)$"
)
_CORRECT = re.compile(
    r"^(?:(?:我|刚才|前面|上一段|这题|的回答|我想|我要|这里|再|先)*"
    r"(?:更正|纠正|修正|说错了|口误|说反了|重新说|改口|不对))"
)
_MEASURE = re.compile(
    r"(?:\d+(?:\.\d+)?|[零一二三四五六七八九十百千万两]+)"
    r"(毫秒|分钟|小时|秒|份|批|张|条|次|人|个|件|%)"
)
_OWNER = re.compile(r"主管|同事|上级|团队|负责人|经理|领导|组长")


def _corrected(partial: str, replacement: str) -> str:
    """Keep a separately stated owner when only a measured task is revised."""
    units = _MEASURE.findall(replacement)
    if (
        len(units) != 1
        or _MEASURE.findall(partial) != units
        or _OWNER.search(replacement)
        or not re.search(
            r"我(?:只|仅|实际|本人)?(?:核对|复核|抽检|抽查|检查|验证|测量)", replacement
        )
    ):
        return replacement
    # Do not reconstruct an edited quote or carry a disputed quantity forward.
    clauses = re.split(r"[,，。;；]", partial)
    if len(clauses) == 2:
        for clause in clauses:
            if (
                _OWNER.search(clause)
                and not _MEASURE.search(clause)
                and "我" not in clause
                and re.search(r"审批|批准|签字|决策", clause)
                and not re.search(r"审批|批准|签字|决策", replacement)
            ):
                return clause + "。" + replacement
    return replacement


@dataclass(frozen=True, slots=True, repr=False)
class Piece:
    reply: str
    prompt: str = ""


def control_only(text: str) -> bool:
    """A stray resume or cancellation must never count as a substantive answer."""
    clean = unicodedata.normalize("NFKC", text).strip().rstrip(_SEP)
    return bool(_RESUME.fullmatch(clean) or _CANCEL.fullmatch(clean))


def parse(text: str, partial: str | None) -> Piece | None:
    """No implicit splice. An empty partial means waiting with no claim yet."""
    # Match on a width-folded copy. Keep the original spelling in evidence.
    raw = text.translate(str.maketrans("，！？；：", ",!?;:")).strip()
    s = raw.rstrip(_SEP)
    if partial is not None and _CANCEL.fullmatch(s):
        return Piece("", DISCARD)
    at_end = _AT_END.search(s)
    at_start = _AT_START.match(s)
    if (
        at_end
        and _REPORTED.search(s[: at_end.start()])
        and not _RESUME.fullmatch(s[: at_end.start()])
    ):
        return None
    waiting = bool(at_end or at_start)
    if at_end:
        s = s[: at_end.start()].strip(_SEP)
    elif at_start:
        s = s[at_start.end() :].strip(_SEP)
    resume = _RESUME.match(s)
    if resume:
        s = s[resume.end() :].strip(_SEP)
    correction = _CORRECT.match(s)
    if not waiting and (partial is None or not (resume or correction)):
        return None
    if partial is not None and _CANCEL.fullmatch(s):
        return Piece("", DISCARD)
    if not s or _EMPTY.fullmatch(s):
        return Piece(partial or "", WAIT)
    # If a bare correction withdraws the segment there is no answer yet.
    if correction and not s[correction.end() :].strip(_SEP).removeprefix("一下"):
        return Piece("", WAIT)
    start = raw.rfind(s, 0, at_end.start() if at_end else len(raw))
    original = text.strip()[start : start + len(s)]
    value = original
    if partial and (resume or correction):
        from packages.voice.brief import check_candidate, check_speech_fields

        # Two otherwise innocuous fragments can form a private field.
        joined = partial + original
        check_candidate(joined)
        check_speech_fields(unicodedata.normalize("NFKC", joined))
        value = _corrected(partial, original) if correction else partial + "。" + original
        check_candidate(value)
        check_speech_fields(value)
    if len(value) > LIMIT:
        return Piece("", OVERFLOW)
    return Piece(value, WAIT if waiting else "")
