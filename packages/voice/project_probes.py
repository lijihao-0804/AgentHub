"""Narrow, local repair of project questions after the caller checks the draft."""

import re
import unicodedata

# Match the request for a role, not a question about how a task was done.
_SCOPE = re.compile(
    r"(?:你|您|本人|具体|主要|亲自|自己|实际|请说明|请问|在(?:这个|该|这次)?(?:项目|团队|工作)[里中]?)*"
    r"(?:(?:负责|承担|参与|做)(?:的|了|的是)?(?:哪|什么)(?:一|些|个)?"
    r"(?:部分|块|环节|工作|任务|内容|模块|职责|事情)?|"
    r"的?(?:具体|主要)?(?:职责|分工|角色|工作内容)是什么)(?:呢)?$"
)
_ROLE = re.compile(
    r"(?:^|[，,；;。]|我(?!们)|本人)(?:只|主要|具体|实际)?"
    r"(?:负责|承担|参与|分工是|职责是|做了)(?!什么|哪|人)[^，,；;。？?]{2,}"
)
_QUESTION = re.compile(r"[^？?。！!\n]+[？?]")
# Never select a detached request for secret values or a purported quotation.
_PRIVATE = re.compile(
    r"口令|密码|密钥|私钥|凭据|令牌|验证码|登录码|暗号|那串|读出|念出|复述|"
    r"token|password|secret|api.?key|[“”「」]|你(?:刚才)?(?:说|提到)",
    re.IGNORECASE,
)
_CHECK = "你会先核对哪条记录来确认这一步的结果？"
_COMPARE = "如果两次检查的结果不一致，你会从哪里开始排查？"


def _key(text: str) -> str:
    # Keep operators, units, numbers and technical names in the comparison.
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"\s+", "", text).rstrip("?。!")
    text = re.sub(r"^(?:(?:请问|请说说|请说明|能否说说|你|您|会|具体|当时),?)+", "", text)
    text = re.sub(r"怎么样|怎么|怎样|如何", "如何", text)
    return text.removesuffix("呢")


def _scope(text: str) -> bool:
    return bool(_SCOPE.fullmatch(re.sub(r"[\s，,?？。]", "", text)))


def _contradicts_correction(question: str, candidate: str) -> bool:
    """Reject a literal attribution the speaker has just explicitly denied."""
    if not re.search(r"你|您", question) or re.search(
        r"如果|假设|假如|并非|没有|不是|不负责", question
    ):
        return False
    denied = re.finditer(
        r"(?:不是我|并非我|我没有|我并未|我没|我不负责)(?:亲自|负责|参与|做过)?"
        r"([^，。！？,;；?]{2,24})",
        candidate,
    )
    return any(m[1].rstrip("的了") in question for m in denied if len(m[1].rstrip("的了")) >= 2)


def improve_probe(
    answer: str, *, material: str, candidate: str, asked: tuple[str, ...], opening: bool
) -> str:
    """Preserve the original wording unless a question is repeated or stacked."""
    previous = {_key(q) for q in asked}
    known_role = (
        any(map(_scope, asked))
        or _ROLE.search(material.strip())
        or (not opening and _ROLE.search(candidate.strip()))
    )

    def redundant(question: str) -> bool:
        return (
            _key(question) in previous
            or bool(known_role and _scope(question))
            or (not opening and _contradicts_correction(question, candidate))
        )

    # Do not split question marks inside quoted speech or a URL.
    questions = [] if re.search(r'[“”「」"《》]|://', answer) else _QUESTION.findall(answer)
    if len(questions) < 2:
        if not redundant(answer):
            return answer
    else:
        for raw in questions:
            question = raw.strip()
            if (
                len(question) >= 5
                and not redundant(question)
                and not _PRIVATE.search(question)
                and not re.match(r"第[二三\d]+个问题|还有呢|然后呢|为什么呢", question)
            ):
                return question
    return _COMPARE if _key(_CHECK) in previous else _CHECK
