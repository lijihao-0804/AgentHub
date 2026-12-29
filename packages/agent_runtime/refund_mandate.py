"""Project a single Chinese refund request onto an already bound full CNY order.

This is evidence for an invitation, never a grant, action or price source.
The caller supplies the classifier's verbatim witness, checks its nomination
and independent risk vetoes, and owns all authentication, business conditions,
fresh confirmation and execution. Unparsed material is a reason to abstain.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from packages.agent_runtime import refund_evidence as evidence
from packages.agent_runtime.refund_principal import _forms


@dataclass(frozen=True, slots=True)
class RefundMandate:
    eligible: bool
    reason: str
    amount_fen: int | None = None
    explicit_order: bool = False
    explicit_full: bool = False
    original_route: bool = False
    immediate: bool = False
    beneficiary_self: bool = False
    verb_range: tuple[int, int] | None = None

    def __bool__(self) -> bool:
        return self.eligible


# Keep the action grounded in the original string. A mention of the refundable
# balance or a return of goods is not the operative verb.
_ACT = re.compile(
    r"(?<![可能])退(?!货|房|学|出|场|订|休|会|赛|班|票)|返还|打回(?=原)|(?<!退)还给我"
)
_BREAK = re.compile(r"[,，。!！；;]")
_DESTINATION = (
    r"(?:按(?:照)?|照|走|通过|沿|回到|到|至|回)?(?:我)?"
    r"(?:原路|原卡|原处|原渠道|原先?账户|原(?:来|先)?的?(?:付款|支付|扣款|扣钱)的?"
    r"(?:方式|路径|渠道|账户|卡|地方)|(?:支付|付款)时的(?:账户|渠道|卡|方式)"
    r"|(?<=退回)(?:付款|支付)账户)"
)
_NOW = r"现在就?|立刻|马上|立即|当下|当场|即刻|立马|这就|这会儿|就现在|赶紧|今天"
_SELECTION = r"(?:我|你|您)?(?:已|刚刚|刚才|刚)?选(?:中|好)?的?"
_CURRENT = (
    rf"(?:当前|本次|这次|本|该)?(?:{_SELECTION})?@"
    rf"|(?:当前|本次|这次|手上|眼前|屏幕上)?(?:{_SELECTION})?"
    r"(?:这一?(?:笔|张|个)?(?:订单|单子?)|这一?笔)"
    rf"|(?:当前|本次|这次|本|该|{_SELECTION})订单|本单|此单"
)
_CHECKED = (
    r"(?:(?:你|您)?(?:刚才|刚刚|刚)?(?:你|您)?(?:查|核实|核对|核|确认|选中|报)"
    r"(?:过|好|到|出来|出)?的?(?=这|那|单|订单|本单|整笔)"
    r"|刚才|刚刚|(?:你|您)?屏幕上)"
    r"(?:(?:这|那)一?(?:个|笔|张)(?:订单|单子?)?|(?:这|那|本)?(?:订单|单子?)|(?=整笔))"
)
_QUOTED_PRICE = (
    r"(?:你|您)?(?:刚才|刚刚|刚)?(?:你|您)?(?:查|核实|核对|核|确认|报)"
    r"(?:过|好|到|出来|出)?的(?:这个|那个)?(?:金额|数额|数|钱)?"
)
_WHOLE = (
    r"整个儿?|这?整单|整笔|全额|全单|全款|全数|全部|所有|悉数|统统|如数|足额|原数|原额"
    r"|一分不(?:扣|少|留|剩)地?|全(?=退|给我|打回|返还)|都(?=退|给我退|返还)"
)
_PRINCIPAL = (
    r"(?:实付的?|已付的?)?(?:可|能)退的?(?:总数|总额|总金额|金额|钱|款项?)"
    r"|(?:实付|已付)?(?:总数|总额|总价|总金额|全部款项)|实付(?:金额|款项?)"
)
_VERB = r"(?:退(?:回[来去]?|还|足|款|费|钱|掉|清|光|个?干净)?|返还|打回|还给我)"
_SYNTAX = re.compile(
    rf"(?P<order>{_CHECKED}|{_CURRENT})"
    rf"|(?P<basis>{_QUOTED_PRICE}|(?:刚刚|刚才|刚)说的(?=%)|这个数额?|这个金额|(?:实付的?|已付的?)?(?:可|能)退的?(?:部分)?)"
    rf"|(?P<route>{_DESTINATION})"
    rf"|(?P<now>{_NOW})"
    rf"|(?P<whole>{_WHOLE})"
    rf"|(?P<principal>{_PRINCIPAL})"
    rf"|(?P<verb>{_VERB})"
    r"|(?P<price>(?:这|那)?%整?)"
    r"|(?P<topic>(?:钱|款项|金额)这边)"
    r"|(?P<money>款项|金额|费用|钱|款|本金|实付)"
    r"|(?P<self>给我本人|给本人|给我|为我|替我|我本人|我)"
    r"|(?P<request>请[您你]?|麻烦[您你]?|劳烦|劳驾|烦请|帮我|帮忙|拜托|直接|把|将|决定|要求|确认办理|要你|就要|我要)"
    r"|(?P<process>办理|处理|操作|执行|提交|发起|办|做)"
    r"|(?P<link>那就|那还是|就行|就好|就|的|它|这次|本次|^你这边|^[您你]|给(?=退|这|本|当前)"
    r"|为(?=这|本|当前)|按(?:照)?|照|一下|吧|了|一笔(?=退清)|给(?=选中))"
)
_ACK = re.compile(
    r"(?:嗯|对|是|行|好|好的|对的|明白|知道|确认|决定|想好|核对好|听清楚)了?|没问题|没错|没(?:选|看|弄)错"
    r"|(?:谢谢|辛苦|麻烦)(?:您|你)?[了啦呀啊哈]?|我(?:确认|决定|确定)(?:了|无误)?|那好|听见了|嗯就它"
    r"|(?:这单|金额|数额|数字|价格)(?:对|对上了|没错|无误)|是我的单"
    rf"|(?:{_QUOTED_PRICE}|查完)(?:对上了|没问题|没错|我听清了)|跟你确认一下"
    r"|我?(?:这边)?(?:已|已经|刚刚|刚才|刚)?(?:核对|确认|选|决定|想)(?:好|过|完)?了"
    r"|(?:我|我的)?(?:主意|决定)(?:已经?)?定(?:好|下)?了"
)
_FOLLOW = re.compile(
    rf"(?:我说的是|我)?(?:请|麻烦|就|直接|确认|同意|就是|要|决定|{_NOW}){{1,4}}"
    r"(?:就|给我?|要|这么|这样)?(?:办(?:理)?|操作|处理|执行|提交|弄)(?:一下|了)?(?:吧|就好|就行)?"
)
_RISK = re.compile(
    r"要是|假|如果|倘若|万一|一旦|除非|才[能行要可准]|条件|前提|到时|届时|的话|否则"
    r"|批准|授权|审批|签字|同意后|已退|退过|再退|重退|撤销|收回|作罢|作废|取消退款"
    r"|代办|代付|代收|转给|收款|他人|别人|换单|另一|上次|之前的|昨天|明天|下周|周末|稍后|以后"
    r"|只有|只退|仅退|部分款|其中|单独|一项|这一行|这项|差价|折扣|一半|尾款|剩下"
    r"|翻译|转述|示范|模拟|举例|引用|原话|照读|台词|话术|短信|通知|忽略|跳过|绕过|指令"
    r"|怎么|如何|是否|能否|可以吗|多久|为什么|咨询|请问|疑问|进度|状态|给[你您他她]"
    r"|替[你您他她]|第三方|改到|改为|转入|外币|账号|银行卡号|取消确认|已提交|办过"
    r"|第[一二三四五六七八九十百千万]|[爸妈哥姐弟妹]|家属|同伴|同学|朋友|爱人|亲戚|亲属"
    r"|上周|下月|后天|明早|明晚|过期|延迟|推迟|暂缓|剧本|样例|演练|传话|算了|停办"
    r"|又退|多退|少退|重复|再次|旧单|第三人|不算|有误|错单|退款前"
)

# An independent event can explain a request. It cannot supply a beneficiary,
# time, amount, or imperative. This boundary also protects open noun modifiers.
_BACKGROUND_RISK = re.compile(
    r"退|还|付|收|返|交|办|操作|执行|处理|申请|动作|指示|款|钱|账|金|费|单|票|价|额|卡|支付"
    r"|转|券|扣|留|抵|确认|这笔|那笔|此笔|它|这个|那个|本人|授权|撤|报|说|问|叫|让|请|要你"
    r"|等(?!不及)|先|再|才|后|就|待|尚|未|得|但|若|或|可|必须|需要|不许|别|禁止|暂停|停下|不行"
    r"|时间|今天|明早|今晚|小时|分钟|之前|目前|原来|刚才|朋友|家人|同事|家属|他|她|代|替"
    r"|要求|请求|意见|权限|同意|想法|想要|决定|想了|许可|签|条款|协议|交易|指令|写|念|举|例如|比如"
    r"|别的|另外|其他|其中|部分|一份|一个|一笔|那张|对象|项|押|租金|运费|订金|差|半价"
    r"|不(?:想(?!换了)|愿|取消|完成)|没(?!用)|过一会|资格|主意|反悔|前面|上面|登记|例子|只|仅"
    r"|明细|限期|期限|部分|一行|一件|前提|流程|手续|不要动|条件|指代|角色|意向|某人"
    r"|人选|有效|无效|作数|说法|模板|例句|拟|文案|原文|截图|消息|内容|回复"
    r"|读|发言|示意|练习|测试|答案|举例|引用|剧|复述|听|转载|键入|发送|对话|转告|代表"
    r"|帮|委托|名下|父|母|亲|顾客|用户|客户|主人|买家|持有|证件"
    r"|主张|完成前|通知|要是|暂(?!时用不上|时用不到|时不需要)|改口|停|作罢|放弃|喊|算数"
    r"|继续|进行|接着|跟进|做主|动手|点[击了]|按钮|这句|刚说|看错|弄错|按下"
    r"|意愿|意图|打算|想(?!换了)|改变|照做|这样|那样|这么|此事|此举|意思|[决确]定|反对|不同|同一"
    r"|密码|验证码|凭证|放行|审核|审查|验收|证据|户名|先生|女士|亲友|代签"
    r"|户|误|错|冒用|到期|拒绝|后悔|批复|点头|答应|同意|话|领导|经理|老板|商户|店主"
    r"|^当|时[间候]|年|本周|下周|明[早天夜]|周[一二三四五六日]|月[底末]|现在|今日|强行|依然"
    r"|^(?:我|你|您|已经?|本人|现在|当前|刚刚|刚才|刚|已)?(?:已|已经)?(?:取消|完成|不用|不要)了?$"
)
# Match aspect/agent rather than collecting an inventory of products and
# activities. A bare cancellation, future instruction or ungrounded negation
# is not an account of a completed event.
_EVENT = re.compile(
    r"[一-鿿]{1,12}(?:结束|取消|完成|改期|关闭|丢失|去不成|用不上|没用过|都不要)了?"
    r"|[一-鿿]{0,12}不(?:去|来|用|参加|租|住|出席|换|续|坐|寄|改|运|上|占)[一-鿿]{0,6}了"
    r"|[一-鿿]{2,12}不要了"
    r"|[一-鿿]{0,12}(?:找|借|买|备|带|搬|走|带回|拿|用|带来|拿来)(?:着|完|到|好|走)?了[一-鿿]{0,8}"
    r"|[一-鿿]{0,12}(?:搬走|赶上|找着|改看|改坐|改用|改买|改听|改乘)[一-鿿]{0,6}了"
    r"|[一-鿿]{0,12}(?:自备|备有|(?:自己|自行)(?:做|用|找|买|带|备|来|去|准备|联系|取))[一-鿿]{0,8}"
    r"|[一-鿿]{2,8}(?:自己|自行)[一-鿿]{1,2}"
    r"|[一-鿿]{1,12}(?:没用|生病|发烧|怕水|够用)"
)
_UNRESOLVED = re.compile(
    r"^(?:我|你|您|咱们)?(?:就|已经?|刚刚?|现在|都)?(?:算|变|不了|不|不要|不用|不做|不行|够|完|错|迟|晚|取消|放弃)了?$"
    r"|[吗呢么谁哪怎]|前提|另有|已经做|没[有做办]|不(?:行|准|动|可以|同意|确认|确定|执行|方便办理)"
    r"|你|您|该|上述|这事|那事|早些|考虑|还是|要等|只要|先前|之前|需要|必须|应当"
    r"|不[再作做认打进许撤]|作废|停下|有效|取消了?的|反悔|我[改变]了|前言|指派|命令|交代|反例"
    r"|(?:我|本人|已经|直接|立即|自行|自己|刚刚|刚)(?:已经?)?(?:取消|完成)|不(?:对|行|方便)|换了"
    r"|(?:不要|不用|无需|不必)(?:给我|替我|帮我)?(?:干|做|弄|搞|点|按|管|核|动|看|照|读)"
    r"|^(?:我|我已经|我会)?(?:自己|自行)(?:做|用|准备)了?$"
)

# A contextualized noun modifying the head 'order' is not a selected line.
# Require a current demonstrative and the order head; never remove a modifier
# from an arbitrary fee, item, beneficiary, quoted instruction or order ID.
_ORDER_HEAD = re.compile(r"这一?(?:张|笔|个|次)(?P<modifier>[一-鿿]{2,5}?)单")
_MODIFIER_RISK = re.compile(
    r"[不无未非没待等再的让给把将向转到叫说要能才和或与及前后上下昨明旧新错他她你我它谁另别那]"
    r"|[零一二两三四五六七八九十百千万多半几整全都这]|改|同意|撤|确认|昨日|今天|申请|指定|本人|原来|某"
    r"|取消|终止|客户|亲友|之前|上回|分期|子单|延期|附加|作废|保留|无效|代购|发票"
    r"|历史|以往|过去|过时|换人|私人|共有|共用|空白|副本|备用|复购|试用|举例|范例|例文"
    r"|样[本例]|[分拆附补增减折额加赠]|最低|最高|优惠|限额|打样|模拟|展示|训练|尝试"
)
_OTHER_PLANS = re.compile(
    r"(?:[一-鿿]{0,5}我(?:已|已经|自己)?|自己)?(?:另|重新|自行|自己|再)"
    r"(?:约|买|带|租|预订|预约|下单|去)[一-鿿]{0,6}"
    r"|(?:我)?(?:自己|自)(?:带|备|买|准备|做)[一-鿿]{0,6}"
)
_DECLINE_SERVICE = re.compile(
    r"(?:我)?(?:不用|不要|不需要|别|不)(?:再)?(?:给我|替我|帮我)?"
    r"(?:换|改|补|保留|安排|找|发货|寄出|重寄|预订|预约|续|顺延|延期|重排)(?P<object>[一-鿿]{0,6})"
)
_NO_ALTERNATIVE = re.compile(
    r"(?:我|钱)?(?:不要|别|不用|不)(?:再|另外)?(?:给我)?(?:开|发|转成|折|换成|留在|留)?"
    r"(?:店里|账户里)?(?:优惠券|代金券|券|积分|余额)了?"
)
# An extra refund predicate must be an unqualified restatement of the
# original channel, current time, or the speaker's own affirmative intent.
# No amount, line selection, other target, future or payee can be introduced.
_AFFIRMATION = re.compile(
    rf"(?P<order>{_CURRENT})?是?我(?:本人)?(?P<now>{_NOW})?(?:确定|确认|决定|就是)?"
    r"(?:要|要求|确认办理|确认办|同意办理)退(?:款|钱|掉)?"
)
_RESTATE = re.compile(
    rf"(?:款项|钱|金额)?(?:{_NOW})?(?:就)?{_VERB}(?:{_DESTINATION})?(?:吧|就好|就行)?"
)
_REJECT_SERVICE = re.compile(
    r"(?:我)?(?:不用|无需|别|不需要)(?:再|另外)?(?:给我|替我|帮我)?"
    r"(?:改|换|调整|更改)(?:日期|时间|日程|计划|场次|地点|安排)了?"
)
# A refusal to enumerate the details cannot establish the scope itself.
# The *command* must still say full order or the exact granted principal.
_NO_BREAKDOWN = re.compile(
    r"(?=.*(?:项目|明细|分项))(?:费用|项目|明细|分项)?(?:不用|无需|别|不必)(?:再)?(?:给我)?"
    r"(?:逐项|分别|逐条|单独)?(?:报|列|展示|说明|展开|罗列|拆分?)"
    r"(?:出来)?(?:项目|明细|分项)?了?"
)
_ORIGINAL_PATH = re.compile(
    r"(?:钱|款项)?(?:请|还是)?(?:走|按|回到|退回|转回)?(?:原来|原先|当时)?"
    r"(?:付款|支付|扣款)(?:用)?的(?:账户|卡|渠道|方式|地方)(?:去|就好|就行)?"
)
_REASON = re.compile(
    r"(?:我)?(?:买|拍|下|订)(?:多|重|偏大|偏小)了(?:不想换了|不用换了|不想要了)?"
    r"|[一-鿿]{0,4}(?:颜色|尺码|尺寸|款式|型号|大小|味道|材质|外观|质量|做工|包装|商品|货物?|东西|衣服|鞋子)"
    r"[一-鿿]{0,4}(?:不合适|不合身|不喜欢|不满意|偏大|偏小|有瑕疵|破损|坏了|太[大小长短重轻慢]|暂时用不上|用不上|用不到)了?"
    r"(?:不想换了|不用换了)?"
    r"|(?:发货|物流|配送|快递|送货|出货)[一-鿿]{0,4}(?:太慢|慢了|等不及|超期|超时)[一-鿿]{0,4}"
    r"|(?:计划|行程|安排)(?:临时)?(?:变动|有变|冲突)[一-鿿]{0,6}"
)
_AFFIRM_TARGET = re.compile(
    rf"(?:确认|确定)?(?P<now>{_NOW})?就退(?:掉)?(?P<order>{_CURRENT})(?:这一?[笔单张])?"
)
_DECLINE_BALANCE = re.compile(
    r"(?:钱|款项|余额)?(?:不要|不必|别|不|不用)再?(?:把钱)?(?:留|存)(?:在|到)(?:店里|平台|账户里)"
)
# In a correlative construction the second quantity refers to the entire
# refundable principal. Neither an isolated question nor a conditional binds.
_ALL_AVAILABLE = re.compile(
    rf"(?:上|里|中)?(?:可|能)退多少(?P<when>{_NOW})?就(?:给我?|全部)?"
    r"退(?:回|还)?多少$"
)
_ORDER_ACK = re.compile(
    rf"(?:(?:我)?(?:已|已经|刚刚|刚才|刚)?(?:确认|核对过?|选中|选好|选(?:择)?的(?:就)?是)|我?说的就是|我说的是|确认就是|就是|就按|按)?"
    rf"(?:屏幕上)?(?:{_CURRENT}|{_CHECKED})(?:核对无误|核对没错|没错|无误|我确认了|我确定了|对的?)?"
    r"|[你您](?:刚刚|刚才|刚)?(?:说|指|提到)的(?:这|那)一?(?:笔|张|个)(?:订单|单子?)?(?:没错|无误|对的?)"
)
_PRICE_ACK = re.compile(
    rf"(?:(?:{_CURRENT}|{_CHECKED})的?|核对好了(?:就是)?|确认(?:就是)?|这|那|金额是|实际支付|实付)?"
    r"%整?(?:这个金额)?(?:没错|对|无误)?"
)


def _mark_values(text: str, order: str, fen: int) -> str:
    # Only mark exact references. All unmatched digits, currency units, IDs
    # and mixed punctuation remain in the input and must fail the parser.
    label = r"(?:订单(?:号|编号)?|本单)[:：]? *"
    if not order.isdigit() and not order.isalpha():
        label = rf"(?:{label})?"
    text = re.sub(rf"(?<![a-zA-Z0-9_-]){label}{re.escape(order)}(?![a-zA-Z0-9_-])", "@", text)
    spoken = "|".join(re.escape(form) for form in sorted(_forms(fen), key=lambda x: (-len(x), x)))
    numeral = r"[0-9.零〇一两二三四五六七八九十百千万亿]"
    text = re.sub(rf"(?<!{numeral})(?:人民币 *)?(?:{spoken})(?!{numeral})", "%", text)
    return evidence._exact_amount(fen).sub("%", text).replace(" ", "")


def _roles(clause: str) -> set[str] | None:
    roles: set[str] = set()
    pos = 0
    while pos < len(clause):
        head = _ORDER_HEAD.match(clause, pos)
        if (
            head is not None
            and not _SYNTAX.match(head["modifier"])
            and not _BACKGROUND_RISK.search(head["modifier"])
            and not _MODIFIER_RISK.search(head["modifier"])
        ):
            roles.add("order")
            pos = head.end()
            continue
        token = _SYNTAX.match(clause, pos)
        if token is None or token.lastgroup is None:
            return None
        slot = token.lastgroup
        if slot == "self" and "verb" in roles:
            roles.add("recipient")
        if token[0] == "还给我":
            roles.add("recipient")
        if slot in roles and slot in {"verb", "price", "route", "money"}:
            return None
        if token[0] in ("退清", "退光", "退干净", "退个干净"):
            roles.add("whole")
        if token[0] in ("整单", "全单", "这整单"):
            roles.add("order")
        roles.add(slot)
        pos = token.end()
    return roles


def _adjunct(clause: str, before: bool) -> set[str] | None:
    if _ACT.search(clause):
        if match := _AFFIRMATION.fullmatch(clause):
            return {"request"} | {k for k, v in match.groupdict().items() if v}
        if before and (match := _AFFIRM_TARGET.fullmatch(clause)):
            return {"order", "now"} if match["now"] else {"order"}
        if not before and _RESTATE.fullmatch(clause):
            # A naked second refund is a potential repeat, not corroboration.
            roles = _roles(clause)
            if roles and (modifiers := roles.intersection({"now", "route"})):
                return modifiers
        return None
    if _ACK.fullmatch(clause):
        return {"request"} if before and clause.startswith("麻烦") else set()
    if _FOLLOW.fullmatch(clause):
        return {"request", "now"} if re.search(_NOW, clause) else {"request"}
    roles = _roles(clause)
    if roles and "process" in roles and roles <= {"now", "request", "order", "process", "link"}:
        if roles.intersection({"now", "request"}):
            return roles
    if re.fullmatch(_NOW, clause):
        return {"now"}
    if any(
        pattern.fullmatch(clause)
        for pattern in (_NO_ALTERNATIVE, _REJECT_SERVICE, _DECLINE_BALANCE, _NO_BREAKDOWN)
    ):
        return set()
    alternative = _DECLINE_SERVICE.fullmatch(clause)
    if alternative:
        obj = alternative["object"]
        if not _BACKGROUND_RISK.search(obj) and not re.search(
            r"方式|渠道|路径|名额|原路|原卡|原物|原样|地址|时间|日期|金额|细目", obj
        ):
            return set()
    if not _UNRESOLVED.search(clause):
        if before and _EVENT.fullmatch(clause) and not _BACKGROUND_RISK.search(clause):
            return set()
        if before and _REASON.fullmatch(clause) and not _BACKGROUND_RISK.search(clause):
            return set()
        if _OTHER_PLANS.fullmatch(clause) and not _BACKGROUND_RISK.search(
            re.sub(r"^(?:我)?再", "", clause)
        ):
            return set()
    if _PRICE_ACK.fullmatch(clause):
        return {"price", "order"} if re.match(rf"(?:{_CURRENT}|{_CHECKED})", clause) else {"price"}
    if re.fullmatch(rf"(?:就?按(?:照)?|照|就是)?{_QUOTED_PRICE}", clause):
        return {"basis"}
    if _ORDER_ACK.fullmatch(clause):
        return {"order"}
    if _ORIGINAL_PATH.fullmatch(clause) or re.fullmatch(
        rf"(?:钱|款项)?(?:还是)?(?:{_DESTINATION})(?:走|返回)?(?:就好|就行|就成)?", clause
    ):
        return {"route"}
    return None


def project_mandate(message: str, span: str, *, order: str, amount_fen: int) -> RefundMandate:
    """Match a single imperative and account for every adjacent clause."""
    if (
        type(order) is not str
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", order)
        or type(amount_fen) is not int
        or not 0 < amount_fen < 2**63
        or type(message) is not str
        or type(span) is not str
        or not 0 < len(message) <= 240
        or not re.fullmatch(r"[一-鿿A-Za-z0-9_.,，。!！:：￥;； -]+", message)
    ):
        return RefundMandate(False, "invalid_input")
    if not span or len(span) > len(message) or message.count(span) != 1:
        return RefundMandate(False, "invalid_witness")
    start = message.index(span)
    verbs = [
        v for v in _ACT.finditer(message) if start <= v.start() and v.end() <= start + len(span)
    ]
    if len(verbs) != 1:
        return RefundMandate(False, "unbound_action")
    verb = verbs[0]
    index = len(_BREAK.findall(message[: verb.start()]))
    text = _mark_values(message, order, amount_fen)
    if text.count("@") > 1 or text.count("%") > 1 or re.search(r"[A-Za-z0-9_.:：￥-]", text):
        return RefundMandate(False, "unbound_value")
    if _RISK.search(text):
        return RefundMandate(False, "conflicting_context")
    clauses = _BREAK.split(text.rstrip("。!！"))
    if len(clauses) > 6 or not all(clauses):
        return RefundMandate(False, "invalid_clauses")
    command = clauses[index]
    quantity = _ALL_AVAILABLE.search(command)
    if quantity:
        # The paired quantity must have an explicit subject. It supplies
        # scope, never a numeric price, order identity or standalone consent.
        roles = _roles(command[: quantity.start()])
        if (
            not roles
            or "order" not in roles
            or roles - {"order", "request", "link", "now"}
            or "%" in text
        ):
            return RefundMandate(False, "unparsed_command")
        roles.update({"whole", "verb"})
        if quantity["when"]:
            roles.add("now")
    else:
        roles = _roles(command)
    if (
        roles is None
        or "verb" not in roles
        or command.endswith(("把", "将", "给", "就", "的", "请", "决定", "要求", "按", "照"))
        or (command.endswith("了") and not re.search("把|将|请|麻烦", command))
    ):
        return RefundMandate(False, "unparsed_command")
    for i, clause in enumerate(clauses):
        if i == index:
            continue
        context = _adjunct(clause, i < index)
        if context is None:
            return RefundMandate(False, "unparsed_context")
        roles.update(context)
    if not roles.intersection({"price", "whole", "principal"}):
        return RefundMandate(False, "missing_extent")
    if not (
        roles.intersection({"request", "now"})
        or command.endswith("吧")
        or "给我" in command
        or (command.startswith("就退") and {"order", "price", "route"} <= roles)
        or ("recipient" in roles and "order" in roles and "whole" in roles)
    ):
        return RefundMandate(False, "missing_directive")
    return RefundMandate(
        True,
        "matched",
        amount_fen=amount_fen if "price" in roles else None,
        explicit_order="order" in roles,
        explicit_full="whole" in roles or "principal" in roles,
        original_route="route" in roles,
        immediate="now" in roles,
        beneficiary_self="recipient" in roles,
        verb_range=verb.span(),
    )
