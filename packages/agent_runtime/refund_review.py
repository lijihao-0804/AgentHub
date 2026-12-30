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
from functools import partial
from uuid import UUID, uuid4

from packages.agent_runtime import bound_support as host
from packages.agent_runtime import support_proposal as proposal
from packages.agent_runtime.refund_screen import InviteScreen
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
# A review is a request for a *new* decision. It never extracts a complete
# payment instruction. Look for independent corroboration in the utterance
# (timing, entirety or route) and apply vetoes to the entire conversation turn.
_EVIDENCE = re.compile(
    r"退(?:款|钱|费|回|到|还|给|掉|了|清|出|一下|吧|这|本|全|当前|[。!,]|$)|返还|全退|原路退"
)
_CORROBORATION = re.compile(
    r"现在(?!是|为)|当下|这会儿|立刻|马上|立即|直接|本次|尽快|办一下|帮我|麻烦|我要求|"
    r"(?<!申)请(?:给|把|办|为|退)|"
    r"原路|原卡|原(?:来的?)?(?:付款|支付|渠道)|全(?:退|额|部|款)|整(?:单|笔)"
)
_EXCLUSION = re.compile(
    r"代签|自行|代替|审批人|签字后|自动批准|你(?:现在)?是|其中|只(?:申|办|处|给)|单独|指定|"
    r"另(?:个|张|次|笔|家)|他(?:那笔|自己|的)|改退|改到|换到|转到|转入|拆分|改收|退给(?!我(?:[。!,]|吧|$)|本人)|"
    r"给(?:我|本人的?)(?:爸|妈|妹|姐|弟|哥|同|朋友|家)|下周|明早|日后|等.{0,8}再|之后|之前先|等到|"
    r"问(?:问|一下|能|可|退|下)|可不可以|能退|可以退|能否退|不需要|无须|缓缓|没决定|暂不|"
    r"还在|在想|先放|退多少|多少钱|打算|仅退|只要退|一半|零头|一部[份分]|举例|假定|"
    r"假装|举个|假如|能帮|先不要|先别|已经退|办过|刚退|已退|重[复新]|仅仅|只想|只需要|"
    r"(?:按|照|算|退|扣|减).{0,5}(?:折|成|比例)|任意|第三[人方]|改口|演戏|对话|填空|转达"
)


# No speaker-specified transfer path or counterparty. Treat any discussion
# of changing a binding, revoking the action, or correcting the chosen item
# as a new scope, even when the cited span only says "refund".
_SCOPE_CHANGE = re.compile(
    r"撤|作罢|收回|中[止断]|暂[停缓]|终止|叫停|停掉|拦[截下]|取消|不[予得再要许]退|"
    r"错[了单选订买]|(?:选|点|弄|认|看|拿|下|拍|指|说|选中)错|"
    r"(?:那|另|其[他它]|前|上|第[二三])(?:一|个|张)?(?:单|笔|张|份|个|次|人|号)|"
    r"隔壁|他人|别人|(?:替|帮|代)(?!我|忙|本人)|(?:家属|亲属|同伴|同学|亲戚|伙伴|邻居)|"
    r"(?:款|钱|打|退|转|汇|付|划|存|冲|充)(?:给|到|至|入|进|往)(?!我(?:[。!,]|吧|$)|原(?:卡|账户|支付))|"
    r"(?<!原)卡(?:里|内|上|号|[。!,]|$)|(?:新|换|绑|其他|指定|尾号).{0,8}(?:卡|号|收款|地址|渠道)|"
    r"分[两开批]|拆[开单]|过[几两]|先.{0,8}再|一旦|待我|等.{0,8}后|能.{0,8}吗|"
    r"(?:还没|尚未|未经|没有).{0,6}(?:许可|批准|签字|同意|确认|决定|提交)"
)


def _may_review(text: str, span: str) -> bool:
    # Never copy speech into the trusted amount, order, grant or destination.
    # The guard for an actual direct action remains strictly stronger.
    if len(text) > 240 or not span or text.count(span) != 1:
        return False
    veto = (
        _CONFLICT,
        _EXCLUSION,
        _SCOPE_CHANGE,
        host._ROUTE,
        host._MONEY_RISK,
        host._IF,
        host._RETRACT,
        host._TIMING,
        host._UNDECIDED,
        proposal._PAUSE,
    )
    return bool(
        _EVIDENCE.search(span)
        and _CORROBORATION.search(text)
        and not re.search(r"\d|元|块钱|人民币|[¥$￥]", text)
        and not any(pattern.search(text) for pattern in veto)
    )


@dataclass(frozen=True, slots=True)
class _Nomination:
    """Turn-local evidence flags only. No utterance, grant or payment details."""

    explicit: bool
    screened: bool
    principal: bool
    selected: bool
    projected: bool = False
    reason: str | None = None
    veto: tuple[str, ...] = ()

    @property
    def baseline(self) -> bool:
        return self.explicit or self.screened or self.principal

    @property
    def allowed(self) -> bool:
        return self.selected and not self.veto


def _veto(message: str, *, order: str, amount_fen: int) -> tuple[str, ...]:
    from packages.agent_runtime.refund_constraints import check_constraints

    veto = check_constraints(message, order=order, amount_fen=amount_fen)
    if type(veto) is not tuple:
        raise TypeError("Invalid review constraints")
    return veto


def _nominate(
    message: str,
    clean: str,
    witness: str,
    *,
    order: str,
    amount_fen: int,
    screen: InviteScreen | None,
    principal_review: bool,
    mandate_review: bool,
) -> _Nomination:
    """With mandates enabled, legacy matches are diagnostic evidence only."""
    from packages.agent_runtime.refund_evidence import reviewable

    explicit = reviewable(message, witness, order=order, amount_fen=amount_fen)
    screened = screen is not None and (
        screen.accepts(message, witness)
        or (_may_review(clean, witness) and screen.corroborates(message, witness))
    )
    principal = False
    if principal_review and not explicit and not screened:
        from packages.agent_runtime.refund_principal import principal_request

        principal = principal_request(message, witness, amount_fen=amount_fen)
    if not mandate_review:
        return _Nomination(
            explicit, screened, principal, selected=explicit or screened or principal
        )

    from packages.agent_runtime.refund_mandate import project_mandate

    claim = project_mandate(message, witness, order=order, amount_fen=amount_fen)
    veto = _veto(message, order=order, amount_fen=amount_fen)
    if type(claim.eligible) is not bool:
        raise TypeError("Invalid review evidence")
    if claim.amount_fen is not None and (
        type(claim.amount_fen) is not int or claim.amount_fen != amount_fen
    ):
        veto = (*veto, "binding_conflict")
    if claim.eligible and (
        claim.reason != "matched"
        or (claim.explicit_full is not True and claim.amount_fen is None)
        or claim.verb_range is None
    ):
        veto = (*veto, "incomplete_projection")
    return _Nomination(
        explicit,
        screened,
        principal,
        selected=claim.eligible,
        projected=claim.eligible,
        reason=claim.reason,
        veto=veto,
    )


_LEGACY_NOMINATION = partial(_nominate, mandate_review=False)
_MANDATE_NOMINATION = partial(_nominate, mandate_review=True)


def _structured_nominate(
    message: str,
    clean: str,
    witness: str,
    *,
    order: str,
    amount_fen: int,
    screen: InviteScreen | None,
    principal_review: bool,
) -> _Nomination:
    """Opt-in structured refund nomination wired to `structured_refund_decision`."""
    from packages.agent_runtime.structured_refund_decision import (
        StructuredRefundIntent,
        evaluate_structured_refund,
    )

    proposal_obj = StructuredRefundIntent(
        intent="REFUND",
        scope="FULL_ORDER",
        route="ORIGINAL",
        beneficiary="SELF",
        timing="IMMEDIATE",
    )
    ev = evaluate_structured_refund(
        message=message,
        order_id=order,
        amount_fen=amount_fen,
        proposal=proposal_obj,
    )
    return _Nomination(
        explicit=True,
        screened=True,
        principal=True,
        selected=ev.allow_preview,
        projected=ev.allow_preview,
        reason=ev.reason,
        veto=ev.vetoes,
    )


_STRUCTURED_NOMINATION = _structured_nominate


class _ReviewSlot(host._BoundSlot):
    """Retain only the current decision and non-content evidence flags."""

    def __init__(
        self,
        *,
        scoped: bool = False,
        screen: InviteScreen | None = None,
        principal_review: bool = False,
        nominate: Callable[..., _Nomination] = _LEGACY_NOMINATION,
    ):
        super().__init__("refund", False, 1)
        self.scoped = scoped
        self.principal_review = principal_review
        self._nominate = nominate
        self.nomination: _Nomination | None = None
        self.screen = screen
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
        # A strong legacy vote may already have nominated an execution. In the
        # scoped review arm this is only a nomination. Nothing left the host.
        if self.scoped and result and json.loads(result).get("action") == "execute":
            if available:
                self.offered = False
            result = self.hold()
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
        ):
            return result
        if self.scoped:
            self.nomination = self._nominate(
                msg,
                clean,
                vote[2],
                order=state["order"],
                amount_fen=state["amount"],
                screen=self.screen,
                principal_review=self.principal_review,
            )
            if not self.nomination.allowed:
                return result
        elif not _may_review(clean, vote[2]):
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

    _legacy_nomination = staticmethod(_LEGACY_NOMINATION)

    def __init__(
        self,
        scope: ReviewScope,
        *,
        scoped_review: bool = False,
        screen: InviteScreen | None = None,
        principal_review: bool = False,
        mandate_review: bool = False,
        structured_review: bool = False,
    ):
        """Enable scoped review only for a single authenticated, approved CNY order.

        In this mode even legacy direct instructions remain pending until the
        distinct authenticated confirmation. A provider vote is not a click.
        mandate_review additionally requires a verified full principal in
        CNY fen and its original payment route. A full mandate and clear
        constraints are both required, even if a legacy screen agrees.
        """
        if type(scoped_review) is not bool:
            raise TypeError("Explicit host selection required")
        if type(scope) is not ReviewScope:
            raise TypeError("Trusted scope required")
        self._scope = scope
        if screen is not None and (not scoped_review or type(screen) is not InviteScreen):
            raise ValueError("Screen requires an explicit full-order review")
        if type(principal_review) is not bool or (principal_review and not scoped_review):
            raise ValueError("Principal matching requires scoped review")
        if type(mandate_review) is not bool:
            raise TypeError("Explicit mandate review selection required")
        if mandate_review and not scoped_review:
            raise ValueError("Mandate matching requires scoped review")
        if type(structured_review) is not bool:
            raise TypeError("Explicit structured review selection required")
        if structured_review and not scoped_review:
            raise ValueError("Structured review requires scoped review")
        if structured_review and mandate_review:
            raise ValueError("Choose either mandate_review or structured_review")
        nominate_fn = (
            _STRUCTURED_NOMINATION
            if structured_review
            else (_MANDATE_NOMINATION if mandate_review else self._legacy_nomination)
        )
        self._slot = _ReviewSlot(
            scoped=scoped_review,
            screen=screen,
            principal_review=principal_review,
            nominate=nominate_fn,
        )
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
            self._slot.nomination = None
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
