"""Local, optional triage for asking a person to inspect a refund.

The classifier has no order data and cannot emit an action, amount, or grant.
Use only with an authenticated, single full-order review. There is deliberately
no serialization protocol for client-supplied scorers or training examples.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from types import MappingProxyType

from packages.agent_runtime import bound_support, refund_evidence, support_proposal


@dataclass(frozen=True, slots=True, repr=False)
class Margin:
    """Immutable, externally fitted character TF-IDF hyperplane. No online learning."""

    intercept: float
    coordinates: tuple[tuple[str, float, float], ...]
    _index: MappingProxyType = field(init=False, compare=False)

    def __post_init__(self):
        if (
            type(self.intercept) is not float
            or not math.isfinite(self.intercept)
            or abs(self.intercept) > 100
        ):
            raise ValueError("Invalid screen metadata")
        if type(self.coordinates) is not tuple or not 0 < len(self.coordinates) <= 100000:
            raise ValueError("Invalid feature set")
        index = {}
        for part in self.coordinates:
            if type(part) is not tuple or len(part) != 3:
                raise ValueError("Invalid coordinate")
            key, idf, weight = part
            if (
                type(key) is not str
                or not 1 <= len(key) <= 3
                or key in index
                or type(idf) is not float
                or type(weight) is not float
                or not 0 < idf <= 100
                or not abs(weight) <= 100
            ):
                raise ValueError("Invalid coefficient")
            index[key] = (idf, weight)
        object.__setattr__(self, "_index", MappingProxyType(index))

    def score(self, text: str) -> float | None:
        if type(text) is not str or not 0 < len(text) <= 240:
            return None
        text = re.sub(r"\s\s+", " ", text.lower())
        counts = Counter(text[i : i + n] for n in (1, 2, 3) for i in range(len(text) - n + 1))
        features = [
            ((1 + math.log(tf)) * self._index[k][0], self._index[k][1])
            for k, tf in counts.items()
            if k in self._index
        ]
        norm = math.sqrt(math.fsum(x * x for x, _ in features))
        return self.intercept + math.fsum(x * w for x, w in features) / norm if norm else None


# A leading explanation can contain cancellations ("the event was
# cancelled"). Never discard financial context, a new subject, a condition,
# a reported instruction or a constraint on the action itself.
_FINANCIAL = re.compile(
    r"退|返还|钱|费|款|金[额钱]|到账|支付|订单|押金|余额|收款|账户|钱包|卡|账单|折扣|报销|平台币"
    r"|这笔|那笔|上[一次笔]|另|代办|替|他|她|本人|明细|项|转[账交]"
)
_QUALIFIER = re.compile(
    r"(?:前|上|另|其[他它]|那)(?:一|个|张)?(?:单|笔|份|件)|下(?:个)?(?:月|周|星期)|到时|再办|过几"
    r"|(?:代|转)(?:述|发|念|交|录)|解释|解读|举例|例句|样例|文案|对话|剧本|模拟|测试|假设|演示"
    r"|抄|照读|复述|翻译|代表|拒绝|未(?:经|授权|同意|批准)|尚未|无须|禁止|[勿莫]"
    r"|口述|练习|扮演|代签|代办|示范|授权书|指定|前提|条件|方可|才|(?<!售)后|(?<!当)前(?=[,。!])|再(?=[,。!])"
)
_META = re.compile(
    r"授权|批准|审批|同意|确认|申请|条件|许可|决定|考虑|没想|暂[时缓停]|还没|等[到我]|先|若|一旦|假|的话"
    r"|说|命令|话术|通知|指令|问|照读|引用|演[示练]|模拟|台词|草稿|[原这]话|[能是]否|流程|举例|请|输入"
)


def _single_request(text: str) -> bool:
    # Never combine instructions with independent amounts or objects.
    # Repeating a verb can, however, specify the original destination for
    # an already explicit full-order instruction.
    if any(
        rule.search(text)
        for rule in (
            _QUALIFIER,
            refund_evidence._OTHER_PARTY,
            refund_evidence._LINE_IN_ORDER,
        )
    ):
        return False
    parts = [s for s in re.split("[,。!]", text) if refund_evidence._REFUND.search(s)]
    if len(parts) == 1:
        return True
    if len(parts) != 2 or not refund_evidence._ENTIRE.search(parts[0]):
        return False
    # Closed restatement grammar. No recipient, product, line or condition.
    suffix = refund_evidence._ORIGINAL.sub("原路", parts[1])
    return bool(
        re.fullmatch(
            r"(?:钱|款项)?(?:照|按)?(?:现在就?|立即|马上)?(?:原路)?"
            r"(?:全额|全部|全)?退(?:款|钱|回|还)?(?:到|至)?(?:原路)?(?:吧|。)?",
            suffix,
        )
        and ("原路" in suffix or refund_evidence._ENTIRE.search(suffix))
    )


def _separable(context: str) -> bool:
    # A preceding, already settled change of plans can legitimately be
    # negative. An instruction about authorization, payment, or process
    # remains in scope even when followed by a complete imperative.
    clauses = re.split("[,。!]", context[:-1])
    if (
        not 1 <= len(clauses) <= 4
        or any(not 1 <= len(c) <= 48 for c in clauses)
        or re.search(
            r"办|操作|处理|执行|提交|单据|本单|指代|这样|这个|这么|上述|动作|继续|发起|请求|立即|现在|立刻|马上",
            context,
        )
    ):
        return False
    return all(
        re.search(
            r"了$|完毕$|结束$|取消$|完成$|已经|刚刚|已[经完成]|没[有能]|(?:不用|不再|无需|别再).+|[不没].+了$",
            clause,
        )
        or (not re.search(r"不|别|撤|缓|取消|改|停|等|没有", clause) and len(clause) >= 4)
        for clause in clauses
    )


@dataclass(frozen=True, slots=True, repr=False)
class InviteScreen:
    """A minimum agreement requirement. Reject unsupported or ambiguous requests."""

    models: tuple[Margin, ...]

    def __post_init__(self):
        if (
            type(self.models) is not tuple
            or not 2 <= len(self.models) <= 10
            or any(type(m) is not Margin for m in self.models)
        ):
            raise ValueError("Expected a small set of trusted local models")
        if len(set(self.models)) != len(self.models):
            raise ValueError("Duplicate model")

    def accepts(self, message: str, span: str) -> bool:
        if (
            type(message) is not str
            or type(span) is not str
            or not 0 < len(message) <= 240
            or not span
            or message.count(span) != 1
            or not refund_evidence._REFUND.search(span)
        ):
            return False
        # An open-topic preamble is tolerated. Any explicit amount, identifier,
        # mixed alphabet, unusual punctuation or line selector still requires
        # an exact parse. A positive prediction cannot override these vetoes.
        if not re.fullmatch(r"[一-鿿 ,。!，！]+", message):
            return False
        text = message.replace(" ", "").replace("，", ",").replace("！", "!")
        witness = span.replace("，", ",").replace("！", "!").replace(" ", "")
        if (
            not witness
            or text.count(witness) != 1
            or any(
                p.search(text)
                for p in (bound_support._ROUTE, bound_support._IF, support_proposal._PAUSE)
            )
        ):
            return False
        # Reject changes to the subject and the force of the request before
        # interpreting either the whole turn or a final imperative. A model
        # margin cannot override reported speech, negation, or a future time.
        if not _single_request(text):
            return False
        if not self._consensus(message):
            return False
        if not refund_evidence._NEGATION.search(text) and self._direct(text):
            return True
        # Evaluate *both* the complete request and a self-contained terminal
        # imperative. No suffix is stripped, and no alternative may cross the
        # classifier's quote. Limit work for punctuation-heavy messages.
        cuts = [m.end() for m in re.finditer("[,。!]", text[: text.index(witness)])]
        for cut in reversed(cuts[-4:]):
            context, command = text[:cut], text[cut:]
            if (
                len(command) < 6
                or not context.strip(",。!")
                or _FINANCIAL.search(context)
                or _META.search(context)
                or not _separable(context)
                or refund_evidence._NEGATION.search(command)
            ):
                continue
            if self._direct(command) and self._consensus(command):
                return True
        return False

    def corroborates(self, message: str, span: str) -> bool:
        """Secondary check on an existing host nomination, never a new route.

        An implicit principal requires a single authenticated whole-order
        transaction. Never infer the amount or route from a text class.
        """
        if (
            type(message) is not str
            or type(span) is not str
            or not 0 < len(message) <= 240
            or not span
            or message.count(span) != 1
            or not refund_evidence._REFUND.search(span)
            or not re.fullmatch(r"[一-鿿 ,。!，！]+", message)
        ):
            return False
        text = message.replace(" ", "").replace("，", ",").replace("！", "!")
        if not _single_request(text):
            return False
        if re.search(
            r"(?<!原)先|待|才|前提|仅|条件|给别人|换成|交给|暂|未定|说的|指定|此前|昨天|前天|曾经|之前|已经退|帮忙查|查一下|得先|[项件]|其中|部分|[两二三四五六七八九十百千万亿]|分[期批次]|明细|折扣",
            text,
        ):
            return False
        # The host must already have nominated the *whole* message. Only
        # let an explicit current command inherit the bound principal.
        # An independent non-financial preamble may describe changed plans.
        segments = re.split("[,。!]", text.strip(",。!"))
        for offset in range(min(len(segments), 4)):
            preamble = ",".join(segments[:offset])
            if preamble and (
                _FINANCIAL.search(preamble)
                or _META.search(preamble)
                or not _separable(preamble + ",")
            ):
                continue
            cmd = ",".join(segments[offset:])
            if (
                not refund_evidence._REFUND.search(cmd)
                or not refund_evidence._COMMAND_CUE.search(cmd)
                or refund_evidence._NEGATION.search(cmd)
                or refund_evidence._SCOPE.search(refund_evidence._ORIGINAL.sub("原路", cmd))
                or re.search("未|没|请勿|批准后|还差|无效", cmd)
            ):
                continue
            if self._consensus(message):
                return True
            # A preapproved CNY order and a closed-scope command allow an
            # invitation only. All actual effects still require a fresh click.
            if refund_evidence.assess(message, span) == "clarify" and all(
                (v := model.score(message)) is not None and v >= 0 for model in self.models
            ):
                return True
        return False

    def _consensus(self, text: str) -> bool:
        return all(
            (value := model.score(text)) is not None and value >= 0.5 for model in self.models
        )

    @staticmethod
    def _direct(text: str) -> bool:
        text = refund_evidence._ORIGINAL.sub("原路", text)
        if not refund_evidence._ENTIRE.search(text) or not refund_evidence._COMMAND_CUE.search(
            text
        ):
            return False
        if any(
            pattern.search(text)
            for pattern in (
                bound_support._ROUTE,
                bound_support._MONEY_RISK,
                bound_support._IF,
                bound_support._TIMING,
                bound_support._RETRACT,
                bound_support._UNDECIDED,
                support_proposal._PAUSE,
                refund_evidence._SCOPE,
                refund_evidence._TOPIC_BOUNDARY,
            )
        ):
            return False
        if re.search(
            r"问|能否|是否|吗|若|假如|先.*再|只|暂|缓|等|撤|取消|改口|的话|待|要是|说|转述|改为|确认后|未同意|通知|模拟|原文|我没|句子|举例",
            text,
        ):
            return False
        return True
