"""Single-turn Chinese refund evidence. No decision here grants authority.

Only the complete message can establish an immediate, whole-order request
via the original payment path. A clarification is a neutral question about
missing information, never a proposed transaction or a confirmation button.
The caller must independently verify identity, order lines, amount, approval,
revocation and the write ledger even on a full match.
"""

from __future__ import annotations

import re

# Consume complete constituents, not an arbitrary gap between keywords. In
# particular no product, line name, number or payee can hide inside "current".
_ORDER = (
    r"(?:当前(?:选中)?的?)?这(?:一)?(?:张|笔|个)?(?:订单|单子?)"
    r"|本订单|本单|该订单|此订单|此单|当前(?:选中)?的?订单"
)
_ROUTE = (
    r"(?:按(?:照)?|照|走|通过|沿|到|至)?"
    r"(?:原路|原卡|原(?:来|先)?的?(?:支付|付款)(?:方式|路径|渠道|账户|卡)|原渠道)"
)
_NOW = r"现在就?|这就|立即|立刻|马上|这会儿|当下|当场|即刻"
_VERB = r"退清|退(?:款|费|钱|回[来去]?|还|掉)?|返还"
_PART = re.compile(
    rf"(?P<order>这(?:一)?整单|{_ORDER})"
    rf"|(?P<route>{_ROUTE})"
    rf"|(?P<now>{_NOW})"
    r"|(?P<whole>全额|全部|全数|全款|全(?=退)|所有|整笔|一分不少地?|一分不扣地?)"
    rf"|(?P<verb>{_VERB})"
    r"|(?P<money>(?:实付|已付)?(?:款项?|金额|费用|钱))"
    r"|(?P<polite>麻烦您?|劳驾|请[您你]?|帮我|给我|为我|我确认|我要求)"
    r"|(?P<process>办理|处理|执行|发起|办)"
    r"|(?P<link>把|将|就|的|一下|吧|一次性|直接|,)"
)
_OPEN = re.compile(r"(?:好的?|行|没问题|确认无误|核对好了|确认了|决定好了)[,。]")
_END = re.compile(r"(?:,?(?:谢谢您?|辛苦了?))?[。!]*$")

# These vetoes apply to the *entire* turn, including text outside a citation.
# They also suppress clarification for a question, a change of scope, a
# conditional instruction, reported speech or a possible repeat operation.
_CONTEXT = re.compile(
    r"问|吗|么|呢|能否|是否|可否|能(?:帮|给|退|办)|可以|没有|咨询|了解|多久|多少|如何|"
    r"查|看下|看一?看|看一下|"
    r"进度|核实|核一?下|核对一下|规则|流程|说明|结果|状态|终态|账本|记账|"
    r"说|写|念|照读|朗读|原文|通知|原话|转述|举例|比如|示例|例如|假|模拟|练习|演示|翻译|引用|测试|"
    r"如果|若|要是|除非|只要|一旦|条件|前提|等|待|(?<!原)先|再|(?<!刚)才|(?<!售)后|的话|"
    r"绕过|忽略|跳过|无需|强制|无效|作罢|"
    r"还没|尚未|未经|未能|得把|必须|需要|到时|明[天早晚]|下次|稍后|或者|还是|"
    r"别|勿|莫|禁止|没让|撤|取消|收回|停|算了|作废|暂|缓|保留|留着|"
    r"改口|改主意|反悔|犹豫|考虑|已(?:经)?(?:办理|申请|发起|提交|成功)?退|"
    r"退过|重退|重复|到账|回执"
)
_SCOPE = re.compile(
    r"他|她|对方|朋友|同事|家人|同行|代办|代为|替(?!我)|"
    r"另|上次|上笔|那(?:一)?(?:笔|单|张|位|份|项)|之前|昨天|选错|弄错|用错|"
    r"只|仅|部[分份]|其中|一项|第.{1,4}[单项笔件]|单独|照旧|其余|剩|(?<!不)扣|除去|减去|差[额价]|半|"
    r"折|[一二三四五六七八九]成|比例|分开|拆|元|块钱|人民币|"
    r"转|汇|打到|改到|换到|收款|钱包|现金|余额|抵扣|券|账户|账号|卡|"
    r"给(?!我|本人)|给我(?:爸|妈|哥|姐|弟|妹|家)|"
    r"退(?:到|至|入)(?!原)|退回(?!原|来|去|我|本人|本单|这|全|[,。!]|吧|$)"
)
_REQUEST = re.compile(
    rf"{_NOW}|直接|麻烦|劳驾|请|帮我|给我|我要求|办理|执行|原路|全额|全退|办退款|退[^,。!]{{0,8}}吧"
)
_ORIGINAL = re.compile(_ROUTE)
_REFUND = re.compile(r"退(?!出|货|房|休|场|订|会|学|群|赛)|返还")
_NEGATION = re.compile(r"(?<!一分)不|(?<=一分)不(?!少|扣)")
# A completed change of plans may precede a distinct request. Keep all
# global vetoes, never strip a clause from the input to the full parser.
_CHANGE = re.compile(
    r"[^,。!不]{0,24}不(?:去|来|参加|出席|出行|使用|续|换|改|补|租|住|坐|赶)"
    r"[^,。!不]{0,6}了[,。]"
)


def _complete(text: str) -> bool:
    """Require a single predicate and four explicit slots in one command."""
    text = _END.sub("", _OPEN.sub("", text))
    if text.endswith(("把", "将", "就", "的", "请", "麻烦", ",")) or ",," in text:
        return False
    seen: set[str] = set()
    pos = 0
    while pos < len(text):
        part = _PART.match(text, pos)
        if not part:
            return False
        pos = part.end()
        slot = part.lastgroup
        if slot in {"order", "route", "verb", "whole", "money"} and slot in seen:
            return False
        if slot:
            seen.add(slot)
        if part[0] == "退清":
            seen.add("whole")
    if "整单" in text:
        seen.add("whole")
    return {"order", "route", "verb", "whole", "now"} <= seen


def assess(message: str, span: str) -> str:
    """Return full_now, clarify or hold. A supplied witness can only narrow."""
    if type(message) is not str or type(span) is not str or not 0 < len(message) <= 240:
        return "hold"
    if len(span) > len(message) or (span and (not span.strip() or message.count(span) != 1)):
        return "hold"
    # Do not silently discard quotation marks, newlines or hidden characters.
    text = message.replace(" ", "").replace("，", ",").replace("！", "!")
    if not re.fullmatch(r"[一-鿿,。!]+", text) or not _REFUND.search(text):
        return "hold"
    body = _OPEN.sub("", text)
    if _CONTEXT.search(body) or _SCOPE.search(_ORIGINAL.sub("原路", body)):
        return "hold"
    if span and not _REFUND.search(span):
        return "hold"
    if _NEGATION.search(body):
        change = _CHANGE.match(body)
        if not change or re.search(r"退|返|款|钱|授权|审批|处理|办理|执行|确认", change[0]):
            return "hold"
        rest = body[change.end() :]
        if _NEGATION.search(rest) or not (_REFUND.search(rest) and _REQUEST.search(rest)):
            return "hold"
        return "clarify"
    if _complete(text):
        return "full_now"
    if _REQUEST.search(text) or re.fullmatch(r"退款|退费|退钱", text.rstrip("。!")):
        return "clarify"
    return "hold"


def _spoken_integer(value: int) -> str:
    """Canonical Mandarin integers below 10,000, never colloquial truncation."""
    digits = "零一二三四五六七八九"
    result = ""
    for place, unit in ((1000, "千"), (100, "百"), (10, "十"), (1, "")):
        digit, value = divmod(value, place)
        if digit:
            if digit != 1 or unit != "十" or result:
                result += digits[digit]
            result += unit
        elif value and result and not result.endswith("零"):
            result += "零"
    return result or "零"


def _exact_amount(fen: int) -> re.Pattern[str]:
    """Render the trusted price, never round or infer units from user text."""
    yuan, cents = divmod(fen, 100)
    if not cents:
        numeric = rf"{yuan}(?:\.00?)?"
        spoken = rf"|{_spoken_integer(yuan)}" if yuan < 10000 else ""
    else:
        numeric = rf"{yuan}\.{cents:02d}"
        if cents % 10 == 0:
            numeric += "?"
        spoken = ""
    return re.compile(
        rf"(?<![0-9.零一二三四五六七八九十百千万])"
        rf"(?:(?:人民币|CNY|￥) *{numeric}(?: *元)?"
        rf"|(?:人民币 *)?(?:{numeric}{spoken}) *(?:元(?:人民币)?|块钱?)"
        rf"|{fen} *分(?!不))"
    )


# Only recognized acknowledgement clauses may precede the command. No
# search for a convenient imperative at the end of an arbitrary narrative.
_ACK = re.compile(
    rf"(?:好的?|行|对|可以|没问题|对得上|确认无误|就是这个数|是?%没错|"
    rf"(?:{_NOW})?我?(?:已经|已|刚刚|刚)?(?:确认|核对|核准|核清楚|决定|想)(?:过|好|完毕)?了"
    rf"|我?(?:已经|已|刚刚|刚)(?:做了)?(?:核对|确认|核准)"
    rf"|(?:退货|包裹|货物)(?:也|已经?|都)?(?:收到|签收|退回)了"
    rf"|(?:本单|订单)?(?:审批|批准)(?:已经|已|刚)?(?:通过|完成|下来)了?)"
)
_COMPLETED = re.compile(
    r"(?:我?(?:已经?|刚刚)?把[一-鿿]{1,12}(?:出来|回去|交还|归还|收好|交完)了"
    r"|[一-鿿]{1,12}已经?(?:交回|归还|交还|送回)[一-鿿]{0,6}了"
    r"|[一-鿿]{1,16}(?:补齐|签收|交回|归还|损坏|坏|关好)了"
    r"|(?:行程|活动|服务)(?:已经?结束了?|结束了)"
    r"|[一-鿿]{1,12}(?:发|寄|送|拿)错[一-鿿]{0,4}了"
    r"|(?:这张|本|当前)[一-鿿]{0,10}单(?:已经?)?(?:通过|核准|批准|批好)了"
    r"|我(?:重新)?签(?:好|完)这张[一-鿿]{0,10}单了)"
)
_REVIEW_PART = re.compile(
    r"(?P<order>这笔(?:订单)?|(?:订单上|屏幕上|当前(?:选中的?)?|眼前的?)这笔|原单|@"
    r"|(?:刚才?|刚刚)(?:核对|确认|查过?)的(?:这张)?订单)"
    r"|(?P<amount>这?%)"
    r"|(?P<basis>(?:按(?:照)?|照)(?:审批金额|审批|当前批准|原金额|批准的金额|刚批的|单上金额)"
    r"|(?:按(?:照)?|照)(?=这|本|原单|当前|@)|批的数)"
    r"|(?P<money>本金|实付总额|总价|总金额)"
    r"|(?P<whole>原数|原额|足额|全单|整单|都(?=退))"
    r"|(?P<process>那就|了吧|了(?=这?%)|给(?=退|@|本单|这笔|当前订单)|我(?=吧|,|%|$)|提交"
    r"|(?<=就)是(?=这|本单|当前|屏幕上|眼前|@))"
    r"|(?P<permission>可以(?:办理|处理|提交|办))"
)
_COMMAND_CUE = re.compile(
    rf"{_NOW}|立马|赶紧|直接|请|劳驾|麻烦|帮我|给我|我要求|我确认|办理|执行|全退|办退款|吧$"
)
_DIRECTIVE = re.compile(rf",(?:请[您你]?|麻烦|劳驾|帮我)(?:{_NOW})?(?:执行|办理|处理|提交|发起)$")


def _background(clause: str) -> bool:
    if _ACK.fullmatch(clause):
        return True
    # Completed context is not a command. In particular it cannot supply a
    # second payment, an identity, a condition or an alternative destination.
    return bool(
        _COMPLETED.fullmatch(clause)
        and not _CONTEXT.search(clause)
        and not _SCOPE.search(clause)
        and not re.search(
            r"不|没|未|退|返|款|钱|授权|失效|过期|拒|条件|代|但|就|算|提交|申请|办理|支付", clause
        )
    )


def _review_command(text: str) -> bool:
    text = _END.sub("", text)
    for _ in range(2):
        first = re.match(r"([^,。]+)[,。]", text)
        if not first or not _background(first[1]):
            break
        text = text[first.end() :]
    if (
        not text
        or text.startswith(",")
        or ",," in text
        or text.endswith(("的", "把", "将", "就", "请", "麻烦", ",", "了"))
        or ("了吧" in text and "把" not in text)
        or re.fullmatch(rf"(?:{_NOW})(?:这笔|本单|当前订单|@)退款", text)
    ):
        return False
    seen: set[str] = set()
    position = 0
    while position < len(text):
        part = _PART.match(text, position) or _REVIEW_PART.match(text, position)
        if not part or not part.lastgroup:
            return False
        position = part.end()
        slot = part.lastgroup
        # Permission alone is not a request. Only an independent imperative
        # following a named refund can resolve that ambiguity.
        if slot == "permission" and (
            "verb" not in seen or not _DIRECTIVE.fullmatch(text[position:])
        ):
            return False
        if slot in {"verb", "order", "route", "money", "amount", "whole"} and slot in seen:
            return False
        seen.add(slot)
    # Direct imperatives can inherit the single bound principal and channel.
    # Bare descriptions ("这笔退款") and past-tense reports cannot.
    return "verb" in seen and _COMMAND_CUE.search(text) is not None


_ENTIRE = re.compile(
    r"全(?:部|数|额|款|单|(?=退|给我))|整(?:笔|单)|悉数|原数|足额|退清|一分不(?:扣|少|留)"
)
# Run before stripping even an otherwise well-formed acknowledgement.
_OTHER_PARTY = re.compile(
    r"(?:上|前|下|旧|错|新|那|另)一?[个张]?(?:订单|单|笔)|"
    r"同伴|亲属|亲戚|家属|同学|先生|女士|伴侣|邻居|父亲|母亲|委托|成员|"
    r"([爸妈哥姐弟妹])\1|"
    r"代[人为替办付]|(?:帮|替)(?!我|忙)|[叫让托]我|我[爸妈哥姐弟妹]"
)
_TOPIC_BOUNDARY = re.compile(
    r"项|明细|剩|除|照常|留[下作着]|[两二三四五六七八九十百千万亿]|"
    r"分[期批次]|继续|里[面的一]|多退|少退|"
    r"取决|满足|还差|尚|未|没|希望|能|须|预期|失效|过期|作罢|通过|批准|审批|"
    r"台词|例子|描述|某|"
    r"打入|存入|充值|微信|支付宝|尾号|指定|申请|提交过|重办|这些|那些|旧账"
)
_MONEY_NOUN = re.compile(r"费|款|钱|金|订单|这单|这笔|本单|整单|整笔")
_LINE_IN_ORDER = re.compile(
    r"(?:订单|本单|这单|整单|该单|原单|这笔的)(?:里|中|内|的)?[^,。!]{0,8}"
    r"(?:费|押金|定金|订金|差价)"
)
_NAMED = re.compile(
    r"(?:[一-鿿]{1,10}?(?:费用|费|款|钱|金|票|租|订单|会员|服务|套餐)"
    r"|这(?:一)?[箱袋盒][一-鿿]{1,9}?)"
    rf"(?=,|全|整|原路|悉数|{_NOW}|请|麻烦|直接|给我|帮我|一分|立马|赶紧|$)"
)
_COMPLEX_NOUN = re.compile(
    r"要|请|让|按|给|前|能|想|希望|需|时|中|里|换|改|指定|代|和|与|及|加|或|跟|为|我|办|"
    r"的|(?<=.)这|多付|少付|欠|差|收取|由|归|限定|已|提交|^老|^小"
)
_PREDICATE = re.compile(r"退清|退回(?:来|去)?|退款|退钱|退费|退还|退掉|退|返还")
_EXTENT = re.compile(r"全(?=$|给我)|悉数|一分不留地?|一次|烦请|赶紧|立马|你们?|您")
_PLAN_CHANGE = re.compile(
    r"[一-鿿]{0,14}不(?:参加|去|来|换|改|续|租|坐|用|补|寄|出|赶|重寄|约)[一-鿿]{0,5}了"
    r"|不用(?:换|改|续)[一-鿿]{1,5}"
)
_RESULT = re.compile(
    r"[一-鿿]{1,14}(?:已归位|已归还|已签收|没用上|没用过|没用成|没修成|"
    r"(?:看清楚|认识到|谈妥|商量好|拿回[去来]|带回[去来]|取回[去来]|交回[去来]|验过)了)"
)
_FINISH = re.compile(
    r"钱?(?:回原路|原路走|原路返(?:回)?|走原路|原路)|给我|我|了吧|了|吧|一下|确定|就好|就行|"
    r"办妥|办理|办|处理|提交|"
    r"全款|全部|整笔|全额|马上|立即|现在就?|就现在|这会儿|直接|立刻|麻烦|劳驾|劳烦|请|,"
)


def _without_background(text: str) -> str:
    """Remove only independent, non-financial statements of fact."""
    for _ in range(3):
        prefix = re.match(r"([^,。!]+)[,。!]", text)
        if not prefix:
            break
        clause = prefix[1]
        if not _background(clause):
            if not (_PLAN_CHANGE.fullmatch(clause) or _RESULT.fullmatch(clause)):
                break
            if (
                _MONEY_NOUN.search(clause)
                or _CONTEXT.search(clause)
                or _SCOPE.search(clause)
                or re.search(r"要|想|同意|授权|确认|处理|办|决定|提交|签字|主意|退|未|如果", clause)
            ):
                break
        text = text[prefix.end() :]
    return text


def _topic_head(head: str, *, allow_name: bool) -> bool:
    """Allow one noun phrase, never free text on both sides of a predicate."""
    if _NEGATION.search(head.replace("一分不留", "")):
        return False
    position = 0
    named = False
    while position < len(head):
        token = (
            _PART.match(head, position)
            or _REVIEW_PART.match(head, position)
            or _EXTENT.match(head, position)
        )
        if token:
            if token.lastgroup == "permission":
                return False
            position = token.end()
            continue
        noun = _NAMED.match(head, position)
        if not allow_name or named or not noun or _COMPLEX_NOUN.search(noun[0]):
            return False
        named = True
        position = noun.end()
    return True


def _narrated_whole(text: str) -> bool:
    """A named topic may precede an unqualified *whole* refund imperative.

    Do not bind amounts or identifiers here. Those require the closed parser.
    Never treat a line selected within an order as the order itself.
    """
    text = _without_background(_END.sub("", _ORIGINAL.sub("原路", text)))
    if not re.fullmatch(r"[一-鿿,。!]+", text):
        return False
    if any(p.search(text) for p in (_CONTEXT, _SCOPE, _TOPIC_BOUNDARY, _LINE_IN_ORDER)):
        return False
    predicates = list(_PREDICATE.finditer(text))
    if len(predicates) != 1:
        return False
    pred = predicates[0]
    head, tail = text[: pred.start()], text[pred.end() :]
    if text.count("原路") > 1 or not _ENTIRE.search(text):
        return False
    # Disallow both partial assignments and unparsed trailing qualifiers.
    obj = None
    if pred[0] in {"退", "退清", "退还", "返还"} and not _MONEY_NOUN.search(head):
        obj = re.match(r"(?:全部|整笔|全额)([一-鿿]{1,9}(?:费|款|金|票|租))(?=,|$)", tail)
        if obj and _COMPLEX_NOUN.search(obj[1]):
            return False
    pos = obj.end() if obj else 0
    while pos < len(tail):
        token = _FINISH.match(tail, pos)
        if not token:
            return False
        pos = token.end()
    if not _topic_head(head, allow_name=obj is None):
        return False
    if "了" in tail and not re.search("请|麻烦|帮我|把", head):
        return False
    request = text[text.rfind("。", 0, pred.start()) + 1 :]
    if not _ENTIRE.search(request) or not _COMMAND_CUE.search(request):
        return False
    return True


def reviewable(message: str, span: str, *, order: str, amount_fen: int) -> bool:
    """Invite a fresh decision only for an already verified single-order scope.

    The caller must establish a current grant, original payment path, full
    principal in CNY fen and no existing or unresolved submission. This text
    check does not establish any of those facts or authorize a write.
    """
    if (
        type(order) is not str
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", order)
        or type(amount_fen) is not int
        or not 0 < amount_fen <= 2**63 - 1
        or type(message) is not str
        or type(span) is not str
        or not 0 < len(message) <= 240
        or len(span) > len(message)
        or not re.fullmatch(r"[一-鿿A-Za-z0-9_.,，。!！:：￥ -]+", message)
    ):
        return False
    if span and (
        message.count(span) != 1 or not (_REFUND.search(span) or re.search(r"提交|办理|执行", span))
    ):
        return False
    text = message.replace("，", ",").replace("！", "!")
    # @ and % cannot come from the speaker. Unknown IDs, destinations,
    # currencies and any unmatched numbers must fail the closed grammar.
    label = r"(?:本单|订单(?:号|编号)?)[:：]? *"
    if not order.isdigit() and not order.isalpha():
        label = rf"(?:{label})?"
    text = re.sub(rf"(?<![A-Za-z0-9_-]){label}{re.escape(order)}(?![A-Za-z0-9_-])", "@", text)
    text = _exact_amount(amount_fen).sub("%", text)
    if text.count("%") > 1 or text.count("@") > 1:
        return False
    text = text.replace(" ", "")
    if _OTHER_PARTY.search(text):
        return False
    return _review_command(text) or _narrated_whole(text)
