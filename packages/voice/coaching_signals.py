"""Sparse, deterministic Mandarin interview observations for one panel turn.

Absence means unknown, never a failed check. A positive is lexical evidence,
not proof of truth, semantic equivalence or candidate ability. Paraphrases,
pronouns and unfamiliar short domain terms often abstain. No history, logging,
model calls or text in the result. Call only within the consented practice flow.
"""

import re
from unicodedata import normalize

from .lexicon import correct_terms
from .project_probes import broad_question, current_claim, supersedes_material
from .public_cards import _grams


def _clean(value: str) -> str:
    if type(value) is not str or len(value) > 8192:
        return ""
    return " ".join(correct_terms(normalize("NFKC", value)).casefold().split())


# Split on conversation scaffolding *before* extracting overlapping phrases.
# Do not join material and speech, or match API inside capital / SQL inside MySQL.
_FILLER = re.compile(
    r"你们|我们|自己|本人|当时|实际|具体|主要|负责|参与|项目|工作|业务|系统|团队|"
    r"方案|过程|问题|这个|那个|这种|这样|哪些|哪个|什么|如何|怎么|为什么|怎样|"
    r"是否|可以|情况|进行|采用|使用|选择|实现|通过|根据|考虑|设计|处理|解决|"
    r"验证|判断|依据|证据|效果|结果|方法|方式|介绍|一下|面试|回答|追问|"
    r"不知道|不清楚|不确定|能不能|有没有|请问|刚才|刚刚|举例|例子|"
    r"[我你他她的是了在和与对把被吗呢呀]"
)
_SHORT = set(
    "缓存 去重 幂等 事务 索引 回滚 死锁 队列 并发 补传 断网 限流 重试 分片 锁表 日志 压测 "
    "库存 支付 订单 派单 排班 调度 盘点 补货 到期 分诊 随访 复诊 退货 对账 核销 "
    "抽检 排课 排练 排产 审批 良率 投诉 流失 转化 留存".split()
)
_WORDS = re.compile(r"(?<![a-z0-9_])[a-z][a-z0-9_]*(?:\+\+|#)?(?![a-z0-9_])")
_IGNORE = set(
    "the and how what why did for you your use used with from this that our was are "
    "can could would please explain tell about which describe".split()
)


def _topics(text: str) -> set[str]:
    terms = {
        w
        for w in _WORDS.findall(text)
        if (len(w) >= 3 or w in {"io", "mq", "gc", "ip", "ai", "c#"}) and w not in _IGNORE
    }
    for phrase in re.findall(r"[一-鿿]{2,}", _FILLER.sub(" ", text)):
        terms.update(g for g in _grams(phrase) if len(g) == 3 or g in _SHORT)
    return terms


_ASK = re.compile(
    r"为什么|为何|什么|怎么|如何|怎样|哪|多少|是否|能否|有没有|吗$|呢$|^(?:what|why|how|which)\b"
)
_REQUEST = re.compile(r"^请(?:你)?(?:说说|讲讲|举例|描述|介绍|说明|解释|给出|谈谈|比较)")
_PREAMBLE = re.compile(r"^(?:好的|明白了|了解了|谢谢)[,。! ]+")


def _question(text: str) -> str:
    text = _PREAMBLE.sub("", text)
    body = re.sub(r"[?。.]$", "", text).strip()
    if not body or re.search(r"[?。!;]|复盘如下|面试结束|建议你", body):
        return ""
    if _REQUEST.search(body) or (text.endswith("?") and _ASK.search(body)):
        return body
    return ""


def _canonical(question: str) -> str:
    # Preserve polarity, quantities and word boundaries, even for nearly identical questions.
    question = re.sub(r"^(?:请问|那么|再问一下)[, ]*", "", question)
    question = re.sub(r"你(?:本人|自己|当时|具体|主要|亲自)", "你", question)
    question = re.sub(r"怎么|怎样", "如何", question).replace("为什么", "为何")
    return re.sub(r"(?<=[一-鿿])[,、 ]+(?=[一-鿿])", "", question)


_EVIDENCE = re.compile(
    r"独立.{0,12}遗漏|对照|分母|替代解释|推翻|"
    r"依据|证据|基线|口径|对照组|样本量|(?:哪|什么).{0,6}(?:日志|指标|记录|数据|信号)|"
    r"如何验证|如何量化|如何证明|如何复现|如何排除|如何定位|"
    r"如何衡量|如何复核|如何确认|如何评估|如何测量|如何排查|"
    r"\b(?:evidence|baseline|measured|verify|validate)\b"
)
_DECISION = re.compile(
    r"取舍|权衡|备选|替代方案|代价|折中|受.{0,6}约束|而不是|"
    r"为何.{0,16}(?:选|用|放弃|决定|改|拆|合并|保留|引入|拒绝|设置|设为|不做)|"
    r"\bwhy .{0,30}\b(?:choose|pick|use|prefer)\b"
)
_RISK = re.compile(
    r"(?:如果|一旦|假如|若).{1,40}(?:失败|超时|中断|异常|重复|冲突|遗漏|失效|不足|丢失)"
    r".{0,16}(?:如何|会发生)|如何.{0,8}(?:兜底|回滚|补偿|避免重复)"
)
_BASIC = re.compile(r"负责.{0,6}(?:什么|哪)|职责是什么|^什么是|^请(?:你)?介绍|做了什么")


def _focus(question: str) -> str:
    if broad_question(question):
        return ""
    if re.search(r"^什么是|^什么叫|定义是什么", question):
        return "basic"
    for key, pattern in (
        ("evidence", _EVIDENCE),
        ("decision", _DECISION),
        ("risk", _RISK),
        ("basic", _BASIC),
    ):
        if pattern.search(question):
            return key
    return ""


_DENIAL = re.compile(
    r"(?:我|自己)(?:还|并|其实|从来)?(?:没有|没|未)(?:实际|亲自)?(?:做过|参与过|实践过|用过|接触过)"
)
_UNCERTAIN = re.compile(
    r"没|不曾|并未|尚未|从未|并非|不是我|未做|未参与|未使用|未上线|未实际|不负责|"
    r"如果|假如|假设|比如|(?<!执行)计划|准备|打算|"
    r"将会|预计|可能|应该|可以|我会|我们会|建议|目标|据说|听说|举例|假想|虚构|"
    r"需要|想要|希望|我想|理论上|我知道|我了解|我学过|我要|我们要|"
    r"应该如何|告诉我|请问|我如何|我怎么|我怎样|同事说|转述|他(?:们)?说"
)
_ACTION = re.compile(
    r"压测|复现|排查|定位|回放|采集|记录了|抽查|抽样|抽检|核对|复核|比对|对比|"
    r"统计|跟踪|访谈|走访|回访|试点|测试|上线|落地|部署|回滚|修复|排班|改造|"
    r"改成|改为|调整|拆分|合并|新增|增加|引入|接入|实现|采用|改用|"
    r"降至|降到|提升|降低|缩短|减少|优化|用.{1,20}(?:做|实现|校验|防止|去重|拦截)"
)
_MEASURE = re.compile(
    r"(?:\d+(?:\.\d+)?|[一二两三四五六七八九十百千万]+)"
    r"(?:%|成|毫秒|秒|分钟|小时|天|周|倍|条|份|家|笔|例|批|次|人|单|(?:ms|qps)(?![a-z]))|"
    r"百分之[零一二两三四五六七八九十百千万]+"
)
_ARTIFACT = re.compile(
    r"日志|监控|链路|火焰图|调用栈|慢查询|执行计划|流水|台账|清单|工单|记录表|"
    r"对照组|问卷|样本|报表|测试集|唯一索引|唯一约束|幂等键|业务编号|"
    r"业务(?:单号|主键)|订单号|分布式锁|消费偏移量|灰度发布"
)
_OTHER_ACTOR = re.compile(r"同事|团队|小组|他们|其他人")


def _practical(text: str) -> bool | None:
    if not text or re.search(r"结束面试并复盘|[?]|[“”「」\x22]", text):
        return None
    if _UNCERTAIN.search(text):
        return False if _DENIAL.fullmatch(text.rstrip("。.")) else None
    for sentence in re.split(r"[。!;]", text):
        # "我们" can describe practical work, never sole decision authority.
        if _OTHER_ACTOR.search(sentence):
            personal = re.search(r"(?:^|,)\s*(?:我(?!们|让|请|安排)|本人)[^,]*", sentence)
            if not personal or _OTHER_ACTOR.search(personal[0]):
                continue
            sentence = personal[0]
        if not _ACTION.search(sentence):
            continue
        if not re.search(r"我(?:们)?|当时|实际|上线后|现场|曾经", sentence):
            continue
        if _MEASURE.search(sentence) or _ARTIFACT.search(sentence):
            return True
    return None


def signals(
    transcript: str, answer: str, previous: str = "", material: str = ""
) -> dict[str, bool]:
    """Compare a coach question with current speech/material and the preceding question."""
    result = {}
    speech = current_claim(_clean(transcript))
    practical = _practical(speech)
    if practical is not None:
        result["coaching_practical"] = practical
    probe = _question(_clean(answer))
    if not probe:
        return result
    topics = _topics(probe)
    if supersedes_material(speech):
        material = ""
    if topics & (_topics(speech) | _topics(_clean(material))):
        result["coaching_relevant"] = True
    focus = _focus(_canonical(probe))
    if focus:
        result["coaching_depth"] = focus != "basic"
    prior = _question(_clean(previous))
    if prior:
        if _canonical(prior) == _canonical(probe):
            result["coaching_repeat"] = True
        elif focus and (other := _focus(_canonical(prior))) and other != focus:
            result["coaching_repeat"] = False
    return result
