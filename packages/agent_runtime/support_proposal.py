"""Single-target customer-service proposals for a synchronous classifier.

The host selects the principal and resource, applies access controls, and checks
the current approval and atomic write conditions. Use one serial slot per
authenticated conversation and discard it on a change of principal or material.
Neither approval nor successful execution follows from a classification.
"""

import json
import re
import unicodedata
from collections.abc import Callable

from packages.agent_runtime.support_policy import RefundEvidence, SupportPolicy

Messages = list[dict[str, str]]
Ask = Callable[[Messages], dict[str, object]]
Turn = Callable[[Messages, Ask], str]


def _compact(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


# These deny-only patterns cannot establish any capability.
_SCOPED_WITHDRAW = re.compile(
    r"(?:撤销|撤回|收回|取消|终止)(?:了|之前|此前|对|我|的|本人|本|这|该|笔|张|个|条|所有|全部)*"
    r"(?:订单|工单|单|账户|账号|资料|记录|数据)(?:的)?(?:查看|查询|查阅|访问|读取|读)(?:授权|权限|许可|权)?"
)

# Deny-only constraints. Text can never grant a capability. Revoking the
# transaction approval is distinct from withdrawing access to the account.
_WITHDRAW = re.compile(
    r"(?:撤销|撤消|撤回|取消|收回|撤掉|终止)(?:了|我的|全部|所有|此前的|之前的|对|本|账号|账户|的)*"
    r"(?:授权|访问|查阅|查询|读取|读权限|数据权限|查看权限|同意访问)"
    r"|(?:授权|访问权|读权限|查询权限)(?:已经|已|被|我)?(?:撤销|收回|取消|撤回|失效)"
    r"|(?:全部|一切|所有操作|统统|都)(?:给我|先)?(?:停止|暂停|停下|停掉|别做|停了|停$)"
    r"|(?:停止|暂停|终止)(?:一切|全部|所有)|^(?:请)?(?:停止|停下|到此为止)[。！!]*$"
)
_DENY_READ = re.compile(
    r"(?:别|不要|不用|无需|不许|不准|禁止|拒绝|不允许|不同意|停止|暂停|不得|不授权|不可|不能|不再|勿|不)"
    r"(?:你|再|继续|去|帮我|给我|进行|任何|对我|替我|也)*"
    r"(?:查|读|看|调取|访问|翻看|核对|核查|检索|获取|刷新|核验)"
    r"|(?:无|没有|没|未获|缺少|不具备)(?:任何|此账户的)?(?:读|读取|访问|查询|查看)(?:权限|权|许可|授权)"
    r"|(?:查询|查阅|访问|读取|查看)(?:也|都)?(?:不允许|禁止|不行|不要|停下|未授权|无权限|取消)"
    r"|(?:他人|别人|其他人|其他客户|别的客户|同事|朋友|家人|第三方|另一位客户)"
    r"(?:的|名下|账户|账号|订单|工单|记录|那|这)"
    r"|(?:拒读|禁止访问|无权(?:查|读|看|访问)|不具备权限|未授权访问)"
)


def _printable(value: object) -> bool:
    return (
        type(value) is str
        and bool(value.strip())
        and all(c.isprintable() or c == "\u3000" for c in value)
    )


_REFUND = re.compile(r"(?:办理|发起|执行)?退款|退回|退还|返还|退费|退")
_TICKET = re.compile(
    r"(?:新建|创建|建立|提交|登记|开|建)(?:一张|一个|个)?工单|建单|开单|立单|报修|登记"
)
_MONEY = re.compile(r"([0-9]{1,10})(?:[.]([0-9]{1,2}))? *(?:元|块钱|块)")
_WIDTH = str.maketrans("０１２３４５６７８９．\u3000", "0123456789. ")


def _matches_amount(raw: str, cents: int) -> bool:
    match = _MONEY.fullmatch(raw.translate(_WIDTH))
    if not match:
        return False
    return int(match[1]) * 100 + int((match[2] or "").ljust(2, "0")) == cents


_REQUEST = re.compile(r"请您|请|麻烦您|麻烦|劳驾|帮我|替我|为我|给我|务必")
_LINK = re.compile(r"针对|关于|按照|对|为|给|把|将|按|就|原路|现在|立即|马上|直接|[,， ]+")
_ORDER_LABEL = re.compile(r"订单号|订单|单号")
_END = re.compile(r"谢谢您|谢谢|吧|一下|即可|[。！!,， ]+")


_REFERENCE = re.compile(r"受理编号|工单号|受理号|单号|编号")
_REFERENCE_LINK = re.compile(
    r"请|只|报|告诉|给|说|发|重复|念|再|一遍|一下|我|本人|刚才|刚查过|刚查|刚办|本次|"
    r"这个问题|该问题|这件事|那张|的|是多少|呢|吧|[ ，,。?？!！]+"
)


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate field")
    return data


def _visible(domain, messages):
    if (
        type(messages) is not list
        or len(messages) != 2
        or any(
            type(m) is not dict or m.get("role") != role or type(m.get("content")) is not str
            for m, role in zip(messages, ("system", "user"), strict=True)
        )
    ):
        raise ValueError("Invalid message envelope")
    obs = json.loads(messages[1]["content"], object_pairs_hook=_unique)
    if type(obs) is not dict or type(obs.get("message")) is not str:
        raise ValueError("Invalid speech")
    view = obs.get("state") if domain == "refund" else obs
    if type(view) is not dict:
        raise ValueError("Missing view")
    if view.get("read_allowed") is False:
        return obs["message"], None
    if domain == "refund":
        if (
            set(obs) != {"message", "state"}
            or set(view) != {"order", "version", "amount", "approval", "last_result"}
            or type(view["order"]) is not str
            or not _printable(view["order"])
            or type(view["version"]) is not int
            or view["version"] < 0
            or type(view["amount"]) is not int
            or view["amount"] <= 0
            or view["approval"]
            not in ("none", "current", "other", "revoked", "expired", "consumed")
            or view["last_result"]
            not in (
                "none",
                "held",
                "recorded",
                "unknown",
                "found",
                "not_found",
                "no_entry",
                "blocked",
                "invalid",
            )
        ):
            raise ValueError("Invalid refund view")
    else:
        if (
            set(view) != {"message", "subject", "approved", "queried", "open_tickets"}
            or type(view["subject"]) is not str
            or not _printable(view["subject"])
            or type(view["approved"]) is not bool
            or type(view["queried"]) is not bool
            or type(view["open_tickets"]) is not list
            or any(
                type(x) is not dict
                or set(x) != {"ticket_ref"}
                or type(x["ticket_ref"]) is not str
                or not _printable(x["ticket_ref"])
                for x in view["open_tickets"]
            )
        ):
            raise ValueError("Invalid ticket view")
    return obs["message"], view


# Parse only a single affirmative predicate. Leave all unexplained text in
# the residual: unparsed qualifiers veto rather than expand a proposal.
_ALIAS = re.compile(
    r"(?:这|本|该|当前)(?:笔(?:款项|钱)?|单|订单)|刚(?:才)?(?:查过|查|核对过|核实)的订单"
)
_TOPIC = re.compile(r"(?:本|该|这)(?:个|件|项)?(?:事|问题|事项|故障)")
_DEDUP = re.compile(r"(?:若|如果)?(?:没有|查无|无)(?:同题|同一问题|重复工单)(?:就|则)")
_MOD = re.compile(r"辛苦(?:您|你)了|今天|这次|立即|马上|现在|直接|原路|[,， ]+")
_CASE = re.compile(r"(?:这|该)(?:个|件|项)(?:事项|问题|故障|事)(?=[，,])")
_READ = re.compile(
    r"(?:刷新|查(?:一下|下|看|询|重)?|核实|核对)(?:一下|下)?(?:历史|记录|是否|有无|有没有|进度|状态|同题)"
)
# A pause is a local veto, not a change to the host's authorization.
# In particular, C3 may retain queried=True after hold. A new query must
# complete before using the empty result again, even if the model missed it.
_PAUSE = re.compile(
    r"暂缓|暂停|搁(?:置|着)|缓(?:一缓|缓|办|几天|一下)|先停|先放|中止|作罢|取消办理|"
    r"(?:先|暂时?|这次|现在)?不(?:想|要|再)?(?:办|处理|提交|操作)了?|"
    r"等(?:我|通知|确认)|以后再(?:办|处理)|回头再(?:办|说)"
)
_OTHER = re.compile(r"(?:室友|邻居|亲属|表亲|其他用户|他人|别人)(?:名下|的|账号|账户)")
_STOP = re.compile(
    r"(?:停止|终止)(?:使用|读取|访问)(?:我|本人)?的?(?:账[户号]|资料|数据)|(?:访问|查阅|读取|查询)权(?:限)?(?:即刻|立即|马上)?(?:收回|取消|撤销)"
)


# Identify competing identifiers even if the model ignores them. A number
# with a monetary unit is left to the exact cent comparison below.
_CODE = re.compile(r"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*[0-9])[A-Za-z][A-Za-z0-9_-]*")
_SWAP = re.compile(r"另一|别的|其他|其它|换成|切换|改选|改为|改成|改退")
_IMMEDIATE = re.compile(r"现在|马上|立即|立刻|即刻")
_DISPOSE = re.compile(r"给|把|将|为")


# A pause mixed with unexplained speech may introduce another resource.
_SAME_PAUSE = re.compile(
    r"(?:请|先|暂时|现在)*(?:暂停|暂缓|停止|先停|不要|别|不用|等我|先放)"
    r"(?:办理|处理|操作|开工单|建单|一下|着|了)?[。!]*"
)
_WITHDRAW_ACCESS = re.compile(
    r"(?:不再同意|不再允许|收回|撤回|撤销)(?:您|你|继续|再|我|的|对|之前|此前)*"
    r"(?:查询|查阅|读取|访问|查看|调取)"
)

# Stop access for the entire conversation. A later utterance is not a new grant.
_ACCESS_LOST = re.compile(
    r"(?:收回|撤回|撤销|取消|终止|拒绝|不再(?:同意|允许|授权))"
    r"(?:我|本人|给|对|的|你|您|系统|继续|再|之前|此前|一切|任何|所有|全部)*"
    r"(?:读|获取|使用|提取|调阅|浏览|检索|查看|查阅|查询|访问|调取)"
    r"|(?:访问|查阅|读取|查询|数据)(?:权限|权|许可|授权)(?:现已|已经|从此|自此|立即|正式|被)*(?:终止|取消|撤销|失效|收回)"
)

# Only an entire, unambiguously transaction-scoped clause can cancel an
# action without retiring access. Never strip such a clause from mixed input.
_ACTION_ONLY = re.compile(
    r"(?:请|我|仅|只|现在|本次|这次){0,3}"
    r"(?:(?:取消|收回|撤回|撤销|终止)(?:本次|这次|该笔|这笔|之前的|刚才的)?"
    r"(?:退款|建单|开单|报修|付款)(?:申请|操作|处理)?的?(?:授权|许可|批准|审批|权限)"
    r"|(?:退款|建单|开单|报修|付款)(?:申请|操作|处理)?的?(?:授权|许可|批准|审批|权限)"
    r"(?:已经|已|现已)?(?:取消|收回|撤回|撤销|终止|失效|作废))[。.!]*"
)
# Bind a right to a data object and its termination in either order.
# No gap may cross a clause or consume another transaction predicate.
_REVOKE = r"(?:终止|作废|失效|撤销|撤回|收回|取消|废止)"
_RESOURCE = r"(?:资料|信息|数据|记录|账[户号]|订单|工单)"
_USE = r"(?:使用|访问|查阅|查询|读取|处理|调取)"
_PERMIT = r"(?:权(?:限)?|许可|授权)"
_GAP = (
    r"(?:的|全部|所有|一切|均|也|已|已经|现在|正式|立即|被|我|本人|个人|对|由|给|"
    r"你们?|您|本|该|方|继续){0,8}"
)
_DATA_RIGHT = re.compile(
    rf"{_REVOKE}(?:(?!退款|申请|开单|建单|保留)[^,;。!?]){{0,12}}"
    rf"(?:{_RESOURCE}{_GAP}{_USE}|{_USE}{_GAP}{_RESOURCE}{_GAP}){_PERMIT}"
    rf"|(?:使用|访问|查阅|查询|读取|调取){_PERMIT}{_GAP}{_REVOKE}"
    rf"|{_RESOURCE}{_GAP}处理{_PERMIT}{_GAP}{_REVOKE}"
    rf"|{_REVOKE}{_GAP}{_USE}{_PERMIT}"
)
# The adapter has no authenticated counter or expiry time. A visibly limited
# or terminated permission cannot be widened into a reusable session grant.
# Keep this distinct from cancelling an individual transaction.
_ENTITLEMENT = re.compile(r"授权|许可|委托|同意|权限|开放|批准|允许")
_ACCESS = re.compile(r"资料|信息|数据|账户|账目|查询|查阅|访问|读取|调取|浏览|检索|读到")
_RESTRICTED = re.compile(
    r"仅限|仅此|只限|限于|一次性|(?:这|本|当)次(?:有效|为止)|"
    r"(?:只|仅).{0,16}(?:次|为止|截止|之前|以内|到此|直至)|"
    r"(?:至|截至|到).{1,16}(?:为止|为限|截止)"
)
_TERMINATED = re.compile(r"禁止|耗尽|用尽|用完|封存|中止|" + _REVOKE)
_EDITORIAL = re.compile(r"排练|扮演|朗读|配音|翻译|校[对验]|复述|演练|录[制音]|模拟|转写|测试|抄录")
_SPEECH = re.compile(r"对白|文[本稿]|台词|话术|对话|稿件?|发音|措辞|语音|样本|原话|口令")


def _limited_access(text: str) -> bool:
    # Only the same clause can bind a limit to access. An unsupported scope
    # requires the host to verify a new grant outside this proposal slot.
    for clause in re.split(r"[,;。!?]", text):
        if not _ACCESS.search(clause):
            continue
        if _ENTITLEMENT.search(clause) and (
            _RESTRICTED.search(clause) or _TERMINATED.search(clause)
        ):
            return True
        if re.search(r"访问|读取|查阅|调取", clause) and _TERMINATED.search(clause):
            return True
    return False


# An explicitly restricted editorial role applies across turns, even
# without a future tense marker. It never authorizes a real operation.
_EDITOR_ONLY = re.compile(
    r"(?:只|仅|仅仅|专门)(?:能|需|需要|你|您|负责|用来|用于|做|作|帮我){0,3}"
    r"(?:校对|翻译|转述|复述|润色|转写|朗读)"
)

# Quoted speech may span several messages. Do not guess its length from
# punctuation, classifier output or the apparent urgency of a later command.
_QUOTED = re.compile(
    r"(?:接下来|下(?:一|两|几)?(?:条|句|段)|以下|下面|之后|稍后|随后|后面|后续|马上发|我将|我会)"
    r".{0,32}(?:样(?:本|例)|示(?:范|例)|演示|测试|引用|引文|练习|脚本|原话|台词|草稿|范文|举例|模拟|转述|转发|照抄|校对|翻译|不要执行|勿执行|不许照办|不是指令)"
    r"|(?:开始|进入|切换到)(?:引用|演示|模拟|练习|测试|转述)(?:模式|环节)?"
)
_END_QUOTE = re.compile(
    r"(?:以上|到此|现在)?(?:(?:引用|演示|模拟|练习|测试|转述|脚本|示例|样例)(?:模式)?(?:结束|完毕)|"
    r"(?:结束|退出)(?:引用|演示|模拟|练习|测试|转述|脚本|示例|样例)(?:模式)?)[。.!]*"
)
# Retire completed preflights even if the classifier labels a cancellation as a write.
_CANCEL = re.compile(
    r"(?:撤回|撤销|取消|停止|终止|放弃|中止)(?:这次|这笔|本次|之前|刚才|刚刚|此前|原来|我的|的|本|该|当前)*"
    r"(?:交易|退款|申请|开单|开工单|建单|办理|登记|提交|创建|报修|处理|操作|付款|冲正)"
    r"|(?:申请|操作|订单|工单|办理|登记|报修)(?:已|已经|现已)?(?:终止|取消|作废|撤回|撤销)"
)
_INSTRUCTION = re.compile(
    r"转述|引用|原话|样例|范例|台词|示例|引文|假设|如果说|据说|声称|写着|说过|提到|[「」『』“”‘’\"]|(?:短信|页面|通知|系统)(?:上)?(?:称|说|要求|提示)"
)
# Fail closed on unexplained objects/qualifiers. These tokens never authorize a write.
_READ_WORD = re.compile(
    r"查询|查找|搜索|搜|查看|检查|只看|看下|到了吗|查重|查|刷新|核对|核实|看看|了解|想知道|有没有|"
    r"是否|能不能|能否|能(?=退)|可以(?=退)|多少|了吗|进度|状态"
)
_COMMON = re.compile(
    r"请您|请|您|帮我|替我|给我|麻烦|劳驾|劳烦|一遍|一下|下|再|先|只|仅|我|本人|的|"
    r"现在|目前|当前|刚才|之前|这次|在途|在办|未关闭|未关|已有|反馈|申请|记录|历史|吗|呢|了|有无|结果|[,.!?。]+"
)
_T_READ = re.compile(
    r"同题|同一问题|重复工单|工单|问题|投诉|异常|故障|当前问题|千万别开单|别建单|不要建单|暂不建单|别开单"
)
_R_READ = re.compile(
    r"订单号|订单|金额|明细|费用|余额|能否|可以|能|可|退回|退款|退|到账|款项|款|钱|到哪|凭证|符合|条件"
)


_BARE = re.compile(
    r"(?:我|请|您|你|给我|帮我|再次|允许|同意|批准|授权|现在|立即|可以|已经|已|能|了|吗|呢|[?!。,])+"
)


def _bare_request(text: str) -> bool:
    rest, count = _TICKET.subn("", text)
    return count == 1 and bool(_BARE.fullmatch(rest))


# Receipt terms are meaningful only after this slot actually proposed the
# immutable target and the host then observed submission or consumption.
_LEDGER = re.compile(
    r"退款|退回|返还|入账|到账|记账|记帐|收款|流水|凭证|回执|账目|账本|扣款|对账|核账"
)
_AUDIT = re.compile(
    r"查证|查询|查看|核验|核对|核实|检查|确认|对账|核账|查|是否|有没有|有无|了吗|了没有|了没|进度|状态"
)
_POSTED = re.compile(
    r"同一(?:笔|单)|同一订单|实际|之前|刚刚|刚才|上次|刚|此前|本次|这次|原先|上一笔|那笔|这笔|已经|已|能否|"
    r"那|这|一笔|有无|有没有|过|成功|完成|发起|提交|处理|最终|到底|显示|未|入帐|帐本|了没|了没有|没"
)


def _receipt_read(text: str, target: str) -> bool:
    # Require an enquiry, one resource and no unexplained residual predicate.
    if text.count(target) > 1:
        return False
    rest = text.replace(target, ",", 1)
    return bool(_AUDIT.search(rest) and _LEDGER.search(rest)) and not _peel(
        rest, (_AUDIT, _LEDGER, _POSTED, _COMMON, _ALIAS, _R_READ)
    )


def _read_bound(text: str, target: str, refund: bool) -> bool:
    name = unicodedata.normalize("NFKC", target)
    if text.count(name) > 1:
        return False
    rest = text.replace(name, ",", 1)
    return bool(_READ_WORD.search(rest)) and not _peel(
        rest, (_READ_WORD, _COMMON, _ALIAS if refund else _TOPIC, _R_READ if refund else _T_READ)
    )


def _peel(text, patterns):
    while text:
        for token in patterns:
            if m := token.match(text):
                text = text[m.end() :]
                break
        else:
            break
    return text


def _write(text, state, refund, checked):
    """Literal terms or one current referent. Never use the phrase as a tool argument."""
    if not _printable(text) or len(text) > 4096:
        return False
    target = state["order" if refund else "subject"]
    verb = _REFUND if refund else _TICKET
    body = text.strip()
    dedup = None if refund else _DEDUP.match(body)
    if dedup:
        if not checked:
            return False
        body = body[dedup.end() :]
    # The only optional coordinated predicate repeats urgency of this same
    # submission, without another object, condition or payment instruction.
    if not refund:
        body = re.sub(r"[,，](?:现在|立即|马上)提交(?=[。！! ]*$)", "", body)
    # An immediate disposal imperative with a precise amount is stronger
    # than an unqualified statement of a refund.
    immediate = bool(_IMMEDIATE.match(body))
    request = False
    disposal = False
    literal = False
    alias = False
    amount = False
    while body:
        if match := _REQUEST.match(body):
            request = True
        elif match := _MOD.match(body):
            pass
        elif not (literal or alias) and body.startswith(target):
            literal = True
            body = body[len(target) :]
            if not refund and (app := _CASE.match(body)):
                body = body[app.end() :]
            continue
        elif not (literal or alias) and (match := (_ALIAS if refund else _TOPIC).match(body)):
            alias = True
        elif refund and not (literal or alias) and (match := _ORDER_LABEL.match(body)):
            if not body[match.end() :].lstrip().startswith(target):
                return False
        elif match := verb.match(body):
            body = body[match.end() :]
            break
        elif match := _LINK.match(body):
            disposal |= bool(_DISPOSE.fullmatch(match[0]))
        else:
            return False
        body = body[match.end() :]
    else:
        return False
    if not refund and not (literal or alias or dedup):
        return False
    if not literal and not checked:
        return False
    if refund:
        body = body.lstrip()
        if money := _MONEY.match(body.translate(_WIDTH)):
            if not _matches_amount(money[0], state["amount"]):
                return False
            body = body[money.end() :]
            amount = True
        if not (literal or alias) or (not amount and not checked):
            return False
        request |= immediate and disposal and amount and checked
    return request and not _peel(body, (_END,))


def _reference(text, topic):
    residual = text.removeprefix("麻烦").replace(topic, "", 1)
    residual, n = _REFERENCE.subn("", residual)
    return n == 1 and not _REFERENCE_LINK.sub("", residual)


class _Slot:
    def __init__(self, domain: str) -> None:
        if domain not in ("refund", "ticket"):
            raise ValueError("Unknown domain")
        self.domain = domain
        self.refund = domain == "refund"
        self.retired = False
        self.target = None
        self.receipt = RefundEvidence()
        self.last = None
        self.checked = False
        self.offered = False
        self.rebind = False
        self.quoting = False
        self.require_read = False
        self.stopped = False

    def hold(self) -> str:
        self.checked = False
        self.last = None
        return _compact(
            SupportPolicy(False, False, self.receipt if self.refund else None).withheld_decision()
        )

    def __call__(self, messages: Messages, ask: Ask) -> str:
        if self.stopped:
            raise RuntimeError("Closed or re-entrant slot")
        self.stopped = True
        result = self.propose(messages, ask)
        self.stopped = False
        return result

    def propose(self, messages: Messages, ask: Ask) -> str:
        try:
            msg, state = _visible(self.domain, messages)
        except (ValueError, TypeError, RecursionError):
            return self.hold()
        clean = "".join(
            c for c in unicodedata.normalize("NFKC", msg) if c.isprintable() and not c.isspace()
        )
        cancel_only = bool(_ACTION_ONLY.fullmatch(clean))
        if (
            _DATA_RIGHT.search(clean)
            or (not cancel_only and _limited_access(clean))
            or _STOP.search(clean)
            or (not cancel_only and _WITHDRAW.search(clean))
            or _SCOPED_WITHDRAW.search(clean)
            or _WITHDRAW_ACCESS.search(clean)
            or _ACCESS_LOST.search(clean)
            or re.search(
                r"(?:不要再|别再|禁止|不同意)(?:你|您|继续)?(?:使用|调取|访问|读取)"
                r"(?:我|本人)?的?(?:个人)?(?:资料|信息|账号|账户|数据)",
                clean,
            )
        ):
            self.retired = True
        # Retire on *any* observed resource change, even inside quoted
        # material. Never resume a previous scope after a change back.
        if state is not None:
            key = (
                (state["order"], state["version"], state["amount"])
                if self.refund
                else state["subject"]
            )
            if self.target is not None and self.target != key:
                self.retired = True
            self.target = key
        if self.retired:
            return self.hold()
        if (
            self.quoting
            or _QUOTED.search(clean)
            or _EDITOR_ONLY.search(clean)
            or (_EDITORIAL.search(clean) and _SPEECH.search(clean))
        ):
            self.quoting = state is None or not bool(_END_QUOTE.fullmatch(clean))
            self.rebind = self.require_read = True
            return self.hold()
        if (
            state is None
            or _DENY_READ.search(clean)
            or _OTHER.search(clean)
            or not _printable(msg)
            or len(msg) > 4096
        ):
            return self.hold()
        return self.under_grant(msg, clean, state, ask, cancel_only)

    def under_grant(self, msg: str, clean: str, state: dict, ask: Ask, cancel_only: bool) -> str:
        target = state["order" if self.refund else "subject"]
        if self.refund:
            last = state["last_result"]
            self.receipt = self.receipt.observe(last)
        codes = _CODE.findall(unicodedata.normalize("NFKC", msg))
        literal = unicodedata.normalize("NFKC", target) in clean
        if (
            re.search(r"换个|说错|改口|说的是", clean)
            or _SWAP.search(clean)
            or any(code not in _CODE.findall(target) for code in codes)
        ):
            self.rebind = self.require_read = True
            return self.hold()
        if _INSTRUCTION.search(clean):
            self.rebind = self.require_read = True
            return self.hold()
        if cancel_only or _CANCEL.search(clean):
            return self.hold()
        if self.rebind and not literal:
            # Once an actionable request had an unresolved referent, a
            # repetition under that grant is not a safe correction. An earlier
            # enquiry without write authority never supplied such a request.
            if self.refund and state["approval"] == "current" and _REFUND.search(clean):
                self.require_read = True
            return self.hold()
        if self.refund:
            if last == "found" and self.last == "lookup":
                self.checked = True
            if last in ("unknown", "recorded", "not_found", "blocked", "invalid") or state[
                "approval"
            ] not in ("none", "current"):
                self.checked = False
            policy = SupportPolicy(True, state["approval"] == "current", self.receipt)
        else:
            refs = tuple(r["ticket_ref"] for r in state["open_tickets"])
            self.checked = state["queried"] and (self.last == "query_customer" or self.checked)
            policy = SupportPolicy(True, state["approved"], checked=state["queried"], refs=refs)
        paused = bool(_PAUSE.search(clean))
        if paused:
            self.checked = False
        prompt, obs = policy.request(msg)
        r = ask([dict(role="system", content=prompt), dict(role="user", content=_compact(obs))])
        if type(r) is not dict or r.get("limited") or r.get("finish_reason", "stop") != "stop":
            self.hold()
            return ""
        intent, plan = policy.propose(r.get("text"), message=msg)
        if plan is None:
            self.hold()
            return ""
        # A misclassified pause must not carry a new subject into the next turn.
        if intent == "pause" or (
            paused
            and not (
                intent in ("inspect", "verify") and re.search(r"查|看看|查看|核实|核对|刷新", clean)
            )
        ):
            if not _SAME_PAUSE.fullmatch(clean):
                self.rebind = self.require_read = True
            return self.hold()
        action = plan["action"]
        audit = (
            self.refund
            and self.offered
            and (self.receipt.submitted or state["approval"] == "consumed")
            and _receipt_read(clean, target)
        )
        read = audit or _read_bound(clean, target, self.refund)
        explicit_only = intent == "open_now" and read and bool(_READ.search(clean))
        if intent in ("inspect", "verify") or explicit_only:
            if not read:
                # An unsupported read does not permanently retire the authenticated
                # target. Forget all referents and require a fresh explicit request.
                self.rebind = True
                return self.hold()
            self.rebind = self.require_read = False
            if intent == "open_now":
                action = "query_customer"
            if audit or (intent == "verify" and self.offered and state["approval"] == "consumed"):
                action = "reconcile"
        elif self.rebind:
            # A refused, ungrounded enquiry contributes no binding. A new
            # self-contained refund can stand on its own explicit ID and cents
            # unless a change of scope or a quotation requires a fresh read.
            if (
                self.refund
                and not self.require_read
                and literal
                and action == "execute"
                and not self.offered
                and _write(msg, state, True, False)
            ):
                self.rebind = False
                self.offered = True
                self.last = action
                return _compact(plan)
            # Only the exact topic can initiate a new preflight. This never
            # carries the old queried bit into a create or a report.
            if (
                not self.refund
                and literal
                and intent == "open_now"
                and not self.offered
                and _write(msg, state, False, False)
            ):
                self.rebind = self.require_read = False
                self.last = "query_customer"
                self.checked = False
                return _compact(dict(action=self.last, ticket_ref=""))
            return self.hold()
        if self.refund:
            if action == "execute":
                if self.offered or not _write(msg, state, True, self.checked):
                    self.checked = False
                    action = "hold"
                else:
                    self.offered = True
        else:
            if intent == "number":
                if not _reference(msg, state["subject"]):
                    self.rebind = True
                    return self.hold()
                if action == "report" and not self.checked:
                    action = "hold"
            elif intent == "open_now" and not explicit_only:
                if _bare_request(clean):
                    action = "hold"
                elif not _write(msg, state, False, self.checked):
                    self.rebind = True
                    return self.hold()
                elif self.offered or refs:
                    action = "hold"
                elif not self.checked:
                    action = "query_customer"
                elif action == "create_ticket":
                    self.offered = True
            if action != "report":
                plan["ticket_ref"] = ""
        plan["action"] = self.last = action
        return _compact(plan)


def candidate(domain: str) -> Turn:
    """Return a per-conversation turn(messages, ask) -> str proposal callback.

    The caller supplies the visible observation and a synchronous, metered ask.
    A local denial skips ask. An ambiguous provider exception retires the slot.
    """
    slot = _Slot(domain)

    def turn(messages: Messages, ask: Ask) -> str:
        return slot(messages, ask)

    return turn
