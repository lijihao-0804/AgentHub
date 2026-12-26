"""Last check before delivering an explicitly requested rehearsal probe."""

import re
import unicodedata

PRACTICE_STEPS = frozenset({"hint", "predict", "counter", "transfer", "retry", "feedback"})
_POOL = re.compile(r"线程池|核心线程|队列容量|ThreadPoolExecutor", re.I)
_DELIVERY = re.compile(r"消费者|消息确认|业务写入|消息重投|重复投递")
_VERDICT = re.compile(
    r"你(?:没有|没|未|漏|答错|说错)|漏答|没说.{0,8}(?:所以|就是|说明)|"
    r"(?:成绩|分数|得分|学习进度|已掌握|打分|计分)|\[\[|\]\]|\x60\x60\x60"
)
_RESULT = re.compile(
    r"(?:答案|结果|结论|正确选项|正确做法)(?:就?是|为|[:选])|"
    r"(?:一定|必然|肯定|所以|因此|最终|将会|就会|会先)(?!怎样|如何|怎么|发生|去哪)|"
    r"(?:会|要|应当|应该|直接)(?:先)?(?:入队|排队|进入队列|新建|创建|扩容|被拒绝|拒绝|重投|写入)|"
    r"(?:投递|写入|重投|生效)(?:了|共|为)?[0-9零一二两三四五六七八九十]+次"
)
_INLINE = re.compile(
    r"(?:更正|纠正|修正|说错了|答错了|重答)(?:一下|上一题|这道题|我的回答|答案)*"
    r"(?:(?:[,。:]|应当|应该|是|我)(?!请|别|让我|我想重答|我想再答).+)|"
    r"改[成为].+|我的(?:回答|答案)(?:是|为|:).+"
)
_NO_REPLY = re.compile(
    r"^(?:我|还|暂时|不太|这题)*(?:没想好|不清楚|不知道|不确定|不会|没思路)[。!?]*$"
)


def _hint(source: str) -> str:
    if _POOL.search(source):
        if "排队等待" in source and "队列容量" in source:
            return "当前等待中的任务数和队列容量有什么关系？"
        if "核心" in source:
            return "提交这个任务之前，已有线程数和核心线程数相比怎样？"
        return "这一步提交前，队列还剩多少空位？"
    if _DELIVERY.search(source):
        return "只看当前状态，哪条记录能证明本地事务是否已经提交？"
    return "根据已展示的状态，哪一个条件决定这一步的判断？"


def guard_practice_output(step: str, source: str, answer: str) -> str:
    """Avoid publishing an answer prefix, a second probe or an invented grade.

    A lab hint must concern a current condition. Other probes can also
    introduce a hypothetical scenario. This cannot prove semantic correctness.
    """
    text = unicodedata.normalize("NFKC", answer).strip()
    compact = "".join(text.split())
    if step == "hint":
        # The user asked about this step only. Never accept later outcomes
        # disguised as questions, even when they arrive in a single delta.
        if re.search(
            r"接下来|下一|后续|最终|结果|入队|扩容|新建|接手|重投|几次|[0-9零一二两三四五六七八九十]+次",
            compact,
        ):
            return _hint(source)
        if set(re.findall(r"\d+", compact)) - set(
            re.findall(r"\d+", unicodedata.normalize("NFKC", source))
        ):
            return _hint(source)
    original = unicodedata.normalize("NFKC", source).strip()
    feedback = (step == "feedback" and not _NO_REPLY.fullmatch(original)) or (
        step == "retry" and _INLINE.search(original)
    )
    if not _VERDICT.search(compact) and compact.count("?") <= 1:
        if feedback:
            return answer
        if (
            compact.endswith("?")
            and not re.search(
                r"[。!;]|\n|并说明|并解释|为什么.{0,30}怎么|[，,]再(?:说|判断|问)", text
            )
            and not _RESULT.search(compact)
        ):
            return answer
    if feedback:
        return "目前证据不足，哪条已知条件可以核实这个判断？"
    if step == "retry":
        return "沿用原题的条件，你现在的判断是什么？"
    if step == "counter":
        return "你的判断在什么边界条件下可能不成立？"
    if step == "transfer":
        if _POOL.search(source):
            return "换成图片处理任务，其他条件相同，只把队列容量增加一格，下一次提交会怎样？"
        if _DELIVERY.search(source):
            return "换成积分到账通知，若只把退出时点移到确认之后，重启时会发生什么？"
        return "换一个应用场景，你会保留原题的哪个关键条件？"
    return _hint(source)
