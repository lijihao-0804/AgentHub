"""Explicit speech acts inside an already consented interview panel."""

import re
import unicodedata
from typing import Literal

Intent = Literal["previous", "current", "replace", "replace_current", "variant", "counterexample"]

_PREFIX = r"(?:请|麻烦)?(?:让我|我想|我要|我想要|我可以|我能不能|能不能让我|我来|我)?"
_WHICH = (
    r"(?:上一?(?:个问题|道题|题|轮)|刚才(?:的)?(?:问题|那题|那道题)|"
    r"这(?:个问题|道题|题|一题)|本题|原题)"
)
_REPEAT = r"(?:重答|重新(?:作答|回答|答)|再答|再回答|重来)(?:一下|一次|一遍)?"
_REPLAY = re.compile(
    rf"{_PREFIX}(?:(?P<before>{_WHICH})?{_REPEAT}(?P<after>{_WHICH})?"
    rf"|(?:更正|纠正|修改)(?:一下)?(?P<fix>{_WHICH})(?:的)?(?:答案|回答|作答)?)"
    r"(?:一下|一次|一遍)?(?:吧|可以吗|吗)?"
)
_CORRECT = re.compile(
    rf"^{_PREFIX}(?P<command>(?:更正|纠正|修正)(?:一下)?(?:{_WHICH})?(?:的?(?:答案|回答|作答))?"
    rf"|(?:{_WHICH}|刚才|我)(?:我)?(?:答错了|说错了|说反了|口误了?)"
    rf"|{_REPEAT}{_WHICH})(?:(?:[ ,、。:;]+|(?=我|是|应该|实际|不是|正确))(?P<reply>.+))?$"
)
_WAIT = re.compile(
    r"(?:请)?(?:让我|我想)?(?:重答|重新回答|再答一次)|"
    r"(?:我|还|暂时|现在|这题)*(?:不知道|不确定|没想好|没想清楚|不会|想不起来|没思路|不清楚)(?:了)?"
)
_VARIANT = re.compile(
    r"(?:请|我想|能不能|帮我|给我)?(?:同一?(?:类|个)?(?:题|原理|考点)再练(?:一次)?|"
    r"再(?:出|来|练)一(?:道|个)?(?:同类题|变式|类似的?题)|"
    r"换(?:一?个|种)?(?:场景|情境|例子)(?:再|继续)?(?:练|问|考)(?:习|我)?"
    r"(?:同一?(?:个|类)?(?:原理|考点|问题|题)|一次|一遍|一下)?)(?:吧|可以吗)?"
)
_COUNTER = re.compile(
    r"(?:请|能否|帮我|给我)?(?:用|拿|出|给)(?:我)?(?:一?个|一道)?"
    r"(?:最小)?反例(?:来)?(?:追问|考考|考|问|让我预测)(?:我)?(?:一下|吧)?"
)


def intent(text: str) -> Intent | None:
    """A quoted command, a refusal or a question about wording is not a retry."""
    raw = unicodedata.normalize("NFKC", text).strip().rstrip("。.!?")
    compact = re.sub(r"[\s,。:;、]", "", raw)
    if match := _REPLAY.fullmatch(compact):
        target = match["before"] or match["after"] or match["fix"] or ""
        return "current" if target.startswith(("这", "本")) else "previous"
    if match := _CORRECT.fullmatch(raw):
        reply = (match["reply"] or "").strip()
        current = bool(re.search("这|本题", match["command"]))
        if not reply or _WAIT.fullmatch(reply):
            return "current" if current else "previous"
        if text.rstrip().endswith(("?", "？")) or re.search(
            r"怎么回答|什么意思|换个话题|下一题|结束面试|不想重答|改问|别再问", reply
        ):
            return None
        return "replace_current" if current else "replace"
    if _VARIANT.fullmatch(compact):
        return "variant"
    if _COUNTER.fullmatch(compact):
        return "counterexample"
    return None
