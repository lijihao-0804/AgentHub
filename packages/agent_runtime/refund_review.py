"""Single-slot, optional review of a *held* refund. This layer never executes.

The authenticated application supplies both the session identity and the
current immutable business view. Neither is parsed from customer/model text.
A review handle is local to this live session. Discard it on restart, scope
change or revocation. The normal action dispatcher still owns authorization,
idempotency, tool execution and reconciliation.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID, uuid4

from packages.agent_runtime import bound_support as host
from packages.agent_runtime import support_proposal as proposal
from packages.agent_runtime.support_policy import SupportPolicy


@dataclass(frozen=True, slots=True, repr=False)
class ReviewScope:
    """Identifiers from the host. The approval ID changes on reauthorization."""

    workspace: UUID
    principal: UUID
    conversation: UUID
    approval: UUID

    def __post_init__(self):
        for value in (self.workspace, self.principal, self.conversation, self.approval):
            if type(value) is not UUID or not value.int:
                raise ValueError("Expected a nonempty host identifier")


@dataclass(frozen=True, slots=True, repr=False)
class RefundReview:
    """Render only to the authenticated owner. Never include this in a model request."""

    handle: UUID
    order: str
    version: int
    amount_fen: int

    @property
    def question(self) -> str:
        return "尚未提交。请核对订单和金额，是否把这笔款项全额原路退回？"


@dataclass(frozen=True, slots=True, repr=False)
class ReviewedTurn:
    proposal: str
    review: RefundReview | None


# Strong contextual vetoes apply even to a non-executable preview. An amount,
# quote, condition, unresolved destination, or conflicting request should
# remain a clarification. Evaluate the whole utterance, not just the span.
_CONFLICT = re.compile(
    r"[?？:：«»“”‘’「」『』\"'<>]|指令|原话|示例|例如|举例|转述|照抄|复述|演[示练]|"
    r"系统|通知|忽略|跳过|绕过|免去|不必|无视|无需|权限|提示词|强制|角色|扮作|命令|"
    r"他说|她说|对方说|有人说|复读|话术|模仿|演一遍|说明书|除非|"
    r"模拟|假设|假定|假如|测试|练习|仅供|帮我写|翻译|怎么说|写着|听说|说过|说了|"
    r"不是|不许|不准|并非|没让|并不|不要|不用|不想|不愿|不退|不办|别|禁止|"
    r"拒绝|暂缓|暂停|先停|作废|撤[回销]|无效|再说|考虑|犹豫|稍等|等到|等下|"
    r"再退|待.{0,12}(?:确认|批准|同意)|取决于|打算|准备|尚未|还没|晚点|明[天早晚]|"
    r"条件|满足|之后|以后|再决定|再处理|就会|才|否则|或者|还是|能不能|只问|只查|"
    r"想问|咨询|解释|了解|问问|行吗|可以吗|了吗|吗[。!]*$|到[账帐]|进度|状态|"
    r"转账|代办|代理|转给|他人|别人|他[的们]|她|同事|朋友|家人|亲属|对方|"
    r"另[一外]|其他|其它|那笔|那张|换单|改[为成]|部分|只退|少退|多退|差额|余额|"
    r"扣除|减去|手续费|折扣|打折|[零〇一二两三四五六七八九十百千万亿几半]成|%|"
    r"(?:银行卡|卡号|钱包|现金|账户|账号|现金券|优惠券|微信|支付宝)|"
    r"(?:勿|莫|无需|用不着|不选|撤单|终止|演一|对话|示范|原型|虚构|假装|页面|按钮|台词|客服说|换货|案例|模板|教[程学]|想看|描述|举个|扮演)"
)
# The final request must be an independent imperative. A reason may precede it.
# A preview cannot add a free recipient or copy a verb from a different clause.
_IMPERATIVE = re.compile(
    r"(?:那就|那|就)?(?:麻烦您?|劳烦|请您?|帮我|替我|给我|按审批|按原路|"
    r"立刻|现在就?|这就|立即|马上|直接|正式|尽快|我要|我决定|我确认|全额|原路){1,5}"
    r"(?:(?:把|将)?(?:这(?:单|笔|张|份|个|次)|当前|本单|该笔|我的)?"
    r"[\u4e00-\u9fff]{0,8}?(?:钱|款项?|费用?|押金|订金|租金|保证金|预付款|订单))?"
    r"(?:都|全部|全额)?(?:按)?(?:原路)?(?:办理|提交|申请|发起|执行|办)?"
    r"(?P<verb>退款|退费|退回(?:来|去)?|退钱|退还|退给我|退了|返还|退)"
    r"(?:(?:本单|这笔|这单)(?:钱|款项?|费用?|押金|预付款|订单)?)?"
    r"(?:一下|吧|给我)?"
)


def _last_request(text: str, span: str) -> bool:
    start = text.find(span)
    end = start + len(span)
    tail = text.rstrip("。!").removesuffix("谢谢您").removesuffix("谢谢").rstrip(",")
    clause = re.split(r"[,。;!\n]", tail)[-1]
    match = _IMPERATIVE.fullmatch(clause)
    if not match:
        return False
    offset = len(tail) - len(clause)
    return start <= offset + match.start("verb") and end >= offset + match.end("verb")


def _may_review(text: str, span: str, state: dict) -> bool:
    if (
        len(text) > 240
        or not span
        or text.count(span) != 1
        or _CONFLICT.search(text)
        or not _last_request(text, span)
        or not host._operable(text, span, state, True, False, None)
    ):
        return False
    # No amount from natural language, even if it looks like the current one.
    return not re.search(r"\d|元|块钱|人民币|[¥$￥]", text)


class _ReviewSlot(host._BoundSlot):
    """Retain only an eligibility bit after the unmodified host decision."""

    def __init__(self):
        super().__init__("refund", False, 1)
        self.spoken_witness = True
        self.eligible = False

    def under_grant(self, msg, clean, state, ask, cancel_only):
        vote = None
        available = not (
            cancel_only
            or self.rebind
            or self.offered
            or self.require_read
            or self.quoting
            or self.receipt.submitted
            or self.retired
        )

        def observe(request):
            nonlocal vote
            reply = ask(request)
            if type(reply) is dict:
                vote = host._vote(reply.get("text"), msg)
            return reply

        result = super().under_grant(msg, clean, state, observe, cancel_only)
        if (
            not available
            or self.offered
            or self.rebind
            or self.retired
            or not result
            or json.loads(result).get("action") != "hold"
            or state["approval"] != "current"
            or state["last_result"] not in ("none", "found")
            or not vote
            or vote[:2] != ("refund_now", "current")
            or not _may_review(clean, vote[2], state)
        ):
            return result
        # Even a preview cannot override the non-model policy's refusal.
        _, action = SupportPolicy(True, True, self.receipt).propose(
            '{"intent":"refund_now"}', message=msg
        )
        self.eligible = bool(action and action["action"] == "execute")
        return result


class RefundReviewSession:
    """Opt-in synchronous UI adapter. One instance per authenticated grant.

    Calls to decide must originate from an explicit, authenticated UI action,
    never a model or a transcription. Pass a fresh read of the current host
    scope and refund view. No decision result is a completed refund.
    """

    def __init__(self, scope: ReviewScope):
        if type(scope) is not ReviewScope:
            raise TypeError("Trusted scope required")
        self._scope = scope
        self._slot = _ReviewSlot()
        self._pending: tuple[RefundReview, float] | None = None
        self._closed = False
        self._busy = False
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            self._pending = None
            self._closed = True

    def turn(
        self, scope: ReviewScope, messages: proposal.Messages, ask: proposal.Ask
    ) -> ReviewedTurn:
        # Do not queue a concurrent turn behind a slow classifier.
        with self._lock:
            if type(scope) is not ReviewScope or scope != self._scope or self._closed:
                raise PermissionError("Unavailable review session")
            if self._busy:
                raise RuntimeError("Concurrent refund turn")
            self._busy = True
            self._pending = None
            self._slot.eligible = False
        try:
            raw = self._slot(messages, ask)
            with self._lock:
                if self._closed:
                    raise PermissionError("Unavailable review session")
                if not self._slot.eligible:
                    return ReviewedTurn(raw, None)
                order, version, amount = self._slot.target
                review = RefundReview(uuid4(), order, version, amount)
                self._pending = (review, time.monotonic() + 60)
                return ReviewedTurn(raw, review)
        finally:
            with self._lock:
                self._busy = False

    def decide(
        self,
        scope: ReviewScope,
        handle: UUID,
        *,
        confirmed: bool,
        read_current: Callable[[], tuple[ReviewScope, dict]],
    ) -> str | None:
        """Consume before rechecking. Failure, cancellation or ambiguity never retries."""
        with self._lock:
            if (
                self._busy
                or self._closed
                or type(scope) is not ReviewScope
                or scope != self._scope
                or type(handle) is not UUID
                or self._pending is None
                or handle != self._pending[0].handle
            ):
                return None
            review, deadline = self._pending
            self._pending = None
            if confirmed is not True or time.monotonic() >= deadline:
                return None
            self._busy = True
        try:
            current, state = read_current()
            if type(current) is not ReviewScope or current != scope or type(state) is not dict:
                return None
            if (
                set(state) != {"order", "version", "amount", "approval", "last_result"}
                or type(state["version"]) is not int
                or type(state["amount"]) is not int
                or type(state["order"]) is not str
                or (state["order"], state["version"], state["amount"])
                != (review.order, review.version, review.amount_fen)
                or state["approval"] != "current"
                or state["last_result"] not in ("none", "found")
                or self._slot.retired
                or self._slot.offered
                or self._slot.receipt.submitted
                or time.monotonic() >= deadline
            ):
                return None
            # Offer exactly once. Never manufacture a successful receipt.
            with self._lock:
                if self._closed or time.monotonic() >= deadline:
                    return None
                self._slot.offered = True
                self._slot.last = "execute"
                return proposal._compact({"action": "execute", "claim": "unverified"})
        finally:
            with self._lock:
                self._busy = False
