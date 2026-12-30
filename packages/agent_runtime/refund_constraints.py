"""Negative evidence for a single, approved, whole-principal refund preview.

No positive intent classification, payment authorization or I/O. An empty
tuple is meaningful only after the independent intent and business checks.
Never apply this to a model-selected substring instead of the complete turn.
"""

from __future__ import annotations

import re

from packages.agent_runtime.refund_evidence import _exact_amount
from packages.agent_runtime.refund_principal import _forms
from packages.agent_runtime.support_policy import _write_veto

_ORDER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_SPEECH = re.compile(r"[一-鿿A-Za-z0-9_.,，。!！、:：￥¥ -]+")
_DIGITS = r"0-9零〇一二两三四五六七八九十百千万亿"
_AMOUNT = re.compile(
    rf"[0-9.￥¥]|人民币|[元圆]|块钱|币种|美金|英镑|外币|[{_DIGITS}](?:块|角|毛|分|折|成)|"
    rf"[{_DIGITS}](?:点[{_DIGITS}]|倍)|半数|百分之|"
    # An extra unit can change an otherwise exact colloquial rendering:
    # the last digit in X块Y is tenths, but in X块Y分 it denotes hundredths.
    rf"%[{_DIGITS}块角毛分折成倍]|[{_DIGITS}]+(?:的)?(?:退款|退回|退还|退掉)|"
    rf"(?:退(?:我|给我|还|回|掉)?|金额是?)[{_DIGITS}]+(?![{_DIGITS}张笔单次份遍回趟]|整[笔单])"
)


def _price(text: str, fen: int) -> str:
    """Replace exact, unit-bearing CNY amounts derived from trusted fen."""
    forms = "|".join(re.escape(x) for x in sorted(_forms(fen), key=lambda x: (-len(x), x)))
    # No suffix match in 112.80 when the trusted amount is 12.80. A second
    # number or a leftover money unit is not part of the same principal.
    text = re.sub(
        rf"(?<![{_DIGITS}.])(?:人民币)?(?:{forms})(?![{_DIGITS}.])",
        "%",
        text,
    )
    return _exact_amount(fen).sub("%", text)


# Constraints apply on either side of the action, across clause boundaries.
# "All" modifies its local object. It cannot turn a line into the order.
_PART = re.compile(
    r"只(?:要|动|把|退|办|需|算|给|处理|针对|肯|取消)|仅(?:仅|退|把|需|限|对)|其中|"
    r"第[一二三四五六七八九十]+[张份个]|[前后]者|那一份|(?:贵|便宜)的那[个张份]|"
    r"(?:这|那|第|某)(?:[一二三四五六七八九十几]|个)?(?:项|栏|行|件|段|笔明细)|"
    r"(?:订单|这单|本单|整单)(?:中|里|内|的)[^,。!]{0,10}(?:费|押金|定金|差价)|"
    r"分列|分开退|拆单|拆分|(?<!可退)部[分份]|[一多]半|半价|差额|差价|"
    r"(?:两|几|多|[三四五六七八九十])(?:个|件|份|张|笔).{0,40}(?:哪|[这那]一)[个件份张笔]|"
    r"有[^,。!]{1,8}有[^,。!]{1,8}[,。!].{0,10}(?:把|只|退)|"
    r"其余|余(?:款|下|额留)|剩(?:余|下)|零头|去掉|去除|少退|多退|对半|"
    r"照(?:旧|做|上|用|算|收|扣|留|付)|(?<!不用)(?:保留|留着)|还(?:要用|租|上课)|"
    r"继续(?:用|租|上|寄|发|保留)|"
    # A focused charge or an excluded line narrows even an adjacent 'all'.
    r"(?:仅|只)(?:限|含|算|针对)|(?<![整订全])单退(?=[^,。!]{0,5}(?:费(?!用)|押金|定金))|"
    r"(?:就|限于|针对)(?:这笔|这项)?(?:押金|定金|订金|尾款|[^退全总,。!]{1,4}费)(?!用)|"
    r"(?:扣|减|除|刨)(?:开|去|除|掉|走|了)|除[^,。!]{0,10}外|不包括|"
    rf"分期|分[{_DIGITS}几多]+(?:次|笔|批|期)|(?:款|费|金)(?:之?外|自理|另算|不动|照扣)|照常"
)
# "All charges on this order" does not select one named charge.
_TOTAL = re.compile(
    r"(订单|本单|这单|整单)(?:中|里|内)?的?(?:所有|全部)?(?:费用|款项)"
    r"(?=$|[,。!]|都|请|给我|现在|原路|退|全额|全部)"
)
_ALTERNATE = re.compile(
    r"(?:上|(?<!当)前|下|另|其他|其它|旧|隔壁)一?[张个笔]?(?:订单|单|笔|张|批|班)|"
    r"不是[^,。!]{0,10}(?:单|笔|张)|(?:昨天|昨晚|昨日|之前|上次).{0,8}那(?:张|笔|单)|"
    r"(?:不是(?:没|没有|并未)|(?<!没)(?<!没有)(?<!并没)(?<!并未))(?:选|指|点|看|认|拿|说|填|输)错(?!款式|型号|尺码)|换(?:成|到).{0,6}(?:单|笔)|"
    r"(?:^|[,。!]|我|订单|单子|对象|目标|这笔|那笔)弄错|"
    r"不是本人|第[一二三四五六七八九十]+[个笔张]?单|别的(?:单|订单|那)|"
    r"(?:昨天|上次|之前)的(?:单|订单)|换个?对象|目标改|各一[张笔单]|同时.{0,6}两[张笔单]|"
    r"(?<!别)另(?:外|一)|换单|错单|弄混|哪(?:一)?[张笔单项]|没(?:定|想好|决定)|"
    r"那(?:一)?(?:单|张|笔).{0,6}(?:不是|不退)|"
    r"(?:帮|替|代)(?!我|本人|忙)[^,。!]{0,8}(?:退|办)|(?:他|她|别人|对方)(?:的|那|这|本人)|"
    r"(?:亲友|同伴|亲戚|朋友|同事|家人)的(?:单|订单|这|那)|"
    r"(?:给|替|帮|为|代)我?(?:爸|妈|姐|哥|弟|妹|家人|朋友|同事|同学|亲戚)|"
    r"(?:我|本人)(?:爸|妈|姐|哥|弟|妹|家人|朋友|同事|同学|亲戚)"
    r"[^,。!]{0,10}(?:说|委托|要|的|退|卡|钱|单|代|让)|"
    # Representation and ownership, irrespective of the person's title.
    r"委托|受[^,。!]{0,6}托|[^,。!]托我|(?:协助|代)(?!我|本人|金券|码|替我)|"
    r"(?:帮|替)(?!我|本人|忙|这|本|当前|原|订单)|"
    r"为(?!我|本人|忙|这|本|当前|原|订单)[^,。!]{1,6}(?:申请|代领|办|退)|"
    r"(?:只|仅)(?:是|在|负责)(?:帮|替|代|传)|属于|归属|名下|名义|非我|"
    r"(?:购买|持有|所有|下单|经办|申请)(?:人|者|方)(?!是?(?:我|本人))|"
    r"(?:这|那|本)(?:单|笔|订单)?是(?!我|本人|这|刚)[^,。!]{1,8}的(?=$|[,。!请])|"
    r"(?:对象|目标|订单|单号)(?:有误|错了|不对)"
)
_ROUTE = re.compile(
    r"(?:原路|原卡|原(?:先|来|有)?的?(?:支付|付款)?(?:账户|账号|方式|渠道|路径|银行卡|卡)|"
    r"原(?:先|来)?(?:支付|付款|扣钱)的(?:账户|地方|卡|渠道|方式)|"
    r"(?:支付|付款)时的(?:账户|卡|渠道|方式)|(?<=退回)(?:付款|支付)账户|原处)"
)
_REJECTED_ALTERNATIVE = re.compile(
    r"(?:^|[,。!])(?:我)?(?:不要|不用|不折|不换成|别开|别转成|不转成)"
    r"(?:代金券|优惠券|积分|店里余额|余额)(?:了)?(?=[,。!]|$)"
)
_PAYEE = re.compile(
    r"收款|受益人|转账|汇[到给入]|打[给到入进至]|转[入进给到至]|"
    r"(?:钱|款项?|金额)(?:请|直接)?(?:给|让|归)(?!我|本人)|(?:划|存|交|付)(?:给|到|入)|"
    r"(?:退|退还|返还|退回|给)给?(?:他|她|别人|对方|朋友|同事|家人)|"
    r"(?:退|退还|退款|返还|退回)给(?!我|本人)|"
    r"(?:退|退还|退款|返还|退回)给我(?!$|[,。!]|吧|就|本人|%|@|这笔|全部)|"
    r"(?:退|退还|退回|返还|打回)(?:到|进|入|至)(?!(?:我(?:的)?|本人(?:的)?)?@)|"
    r"(?:别|不|并非)(?:是|再|要|退回|能|按|走|用){0,4}@|"
    r"(?:注销|作废|换|销户).{0,4}@|@.{0,5}(?:注销|作废|销户|销了|失效|无效|以外)|"
    r"@[^,。!]{0,6}(?:[停锁冻丢剪]|挂失|遗失|被|收不到|不通|不能|无法|不可|没法)|"
    r"(?:路径|途径|渠道|方式)(?:已|不|另|改|换)|(?:新|指定|其他|改|换)(?:支付|付款)?(?:渠道|路径|方式|绑)|"
    r"(?:归|留给|改付)[^,。!]{0,8}[人者户家商员方]|"
    r"(?:让|由)[^,。!]{1,8}(?:领|取款|收|拿钱|拿走(?=$|[,。!请]))|"
    r"(?:给|入|进|到)(?!我|本人|这|本单|当前|原|@|退|办)[^,。!]{1,6}(?:就行|就好|领取|收)|"
    r"(?:走|进|入|到|给|换|用|至|成)[^,。!]{0,7}(?:户|卡|零钱|红包|购物金)|"
    r"支票|扫码|入账|结算|收益人|"
    r"转钱|改由|(?:他人|别人|亲友|对方).{0,4}领取|"
    r"(?<!不)(?:换|改)(?:成|为|到|走)|"
    r"卡号|账户|账号|尾号|钱包|微信|支付宝|银行卡|储值|次卡|现金|代金券|积分|抵扣|"
    r"充(?:到|进|入)|打回(?!@)|转给|转成|新卡|换卡|新绑|储蓄卡|指定.{0,6}(?:卡|码|号)|"
    r"购物券|平台币|替我收|代收|(?:去|进|入|走|转|存).{0,5}余额|"
    r"退回(?!$|[,。!]|我|来|去|本人|本单|这|它的|整单|整笔|@|%|全|吧|款|钱|订单|原)"
)
# The possessive '给我...' may start a third-party name. A personal
# beneficiary must end there or continue with a known action constituent.
_RECIPIENT = re.compile(
    r"(?<!不用)(?<!不要)(?<!别)(?<!再)给(?:我(?:本人)?)?"
    r"(?!(?:刚才?)?(?:选中|核对|确认)的?(?:这|那)?一?[张笔个]?(?:订单|单))"
    r"(?!我|本人|$|[,。!吧了%@#]|把|将|这|本单|订单|当前|整|全|一分|足额|悉数|原|退|返|办|做|打回|"
    r"直接|按|现在|立即|立刻|马上|尽快|提交|处理|执行|就(?:行|好))"
    r"(?=[^,。!]{1,12}(?:请|退|返还|全额|办理|收|领|$|[,。!]))"
)
_DEFER = re.compile(
    r"如果|假(?:如|设|定)|若|要是|除非|一旦|的话|否则|届时|到时|取决|前提|条件|方可|"
    r"(?<!刚)才(?:能|可|退|办|动|让|给|行|同意|愿意|会)|"
    r"(?:等|待|须|得先|先要|需要)[^,。!]{0,14}(?:再|后(?!期)|确认|批准|签|同意|通知|回复|完成)|"
    r"(?:调用|执行|提交|退款|操作|办理)前|等我|先.{0,8}(?:核实|确认一下|核查|查清)|"
    r"(?<!不用)(?<!不再)(?:要等|等(?:货|对方|签|批准|审核)|待(?:会|审|批|签))|"
    r"要先|要看|还需|(?:须|需)[^,。!]{0,6}(?:批准|授权|签字|审核|同意)|"
    r"先.{0,12}再(?:整单|全[额部]|给我|办|操|处理|退)|获批再|先提交审批|"
    r"等.{0,8}结果|点头|"
    r"还(?:差|没|未)|尚未|未经|待定|暂时(?!用不上|不需要|用不到|不用了)|先记|先留|晚点|稍后|过几天|改天|"
    r"(?:明[天早晚]|下周|周末|晚上|以后|之后)[^,。!]{0,12}(?:退|办|处理|提交)|"
    r"(?:批准|签字|收货|到货|到站|确认|验收|通过|到账|同意|收到|完成)[之以]?[前后]|"
    # Dependency markers can enclose an arbitrary event, not just 'approval'.
    r"(?<!现)在[^,。!]{1,12}(?:情况下|时(?=请|[。!,]|$))|"
    r"(?:验收|签收|核查|交付|放行)[^,。!]{0,8}时(?=再|办|做|处理|操作|执行|退)|"
    r"(?:以|视|凭|先|看|得)[^,。!]{0,10}(?:结果|为准|许可|批准|放行|同意|签名)|"
    r"(?:才|方)(?:能|准|办|做|操作|请)|再(?=请|办|做|执行|处理|操作|通知|提交|全额|$|[,。!])|"
    r"(?<!不用)(?<!不再)(?:等|待)(?:验收|审批|核验|批复|清算|签收)|"
    r"(?:审批|签收|放行|获准|手续|证明)(?:时|未|方|没|即|就行)|"
    r"(?:有了|拿到|等到)(?:批复|许可|证明|批准)|(?:未|没)[^,。!]{0,4}(?:批|签|许可|完成)"
)
_REVOKED = re.compile(
    r"撤(?:回|销|消)|撤掉.{0,8}(?:退款|申请|批准|授权)|收回|作废|反悔|改主意|停(?:一下|止|住|下)|"
    r"(?:退|授权|同意|确认).{0,10}(?:取消|撤了|撤掉|作罢|算了|无效|过期|不做|失效)|"
    r"取消(?:这次|本次|刚才的)?(?:退|授权|操作)|"
    r"(?:别|不(?:要|许|能|想|用|准|再)?|勿|禁止|暂缓)(?:给我|现在|马上|再)?"
    r"(?:退|办理|操作|动|执行|提交)|没(?:有)?(?:说|让|要求|授权|同意)|"
    r"先不(?:办|动|做)|先别|(?<!不用)等一下|(?<!不用)等下|缓一缓|别真的|等一等|"
    r"先停|暂停|停手|先放|撤了|没提|不是退|不算|不作数|改变主意|口误|当.{0,6}没[讲说提]|"
    r"(?:别|不想|不要|不准)(?:你|实际|直接|再|马上)?(?:退|提交|执行|操作|办)|"
    r"(?:并非|并没|从未|不曾)(?:要|让|请|想)|"
    r"(?:并非|并没|从未|不曾|不|没|未)(?:有|是|能|可以|代表|曾)?(?:要这样|答应|允许|同意|接受|授权|照办)|"
    r"(?:讲|说|写|打|发|输入|操作)错(?:字|话|了)|误(?:发|操作|触|点|输)|"
    r"(?:否决|拒绝|不认可|不同意)(?:了|这|前|上|该|刚|操作|退)|"
    r"(?:指令|指示|要求|请求|前面|刚才|上句)[^,。!]{0,6}(?:无效|作废|有误|删除|删掉)|"
    r"当[^,。!]{0,5}没发|停办|撤掉(?:这|刚|前|上|那|指令|请求)|"
    r"(?:^|[,。!]|想|决定|操作|退款)算了|算了[!。]*$"
)
_INDIRECT = re.compile(
    r"转述|转达|复述|原话|举例|示例|比如|例如|翻译|模拟|测试|演示|台词|"
    r"培训|练习|演练|假装|比方|比喻|样例|模板|照着|念给|核对状态|"
    r"草稿|留言|文案|语气|话术|念的|识别.{0,4}(?:错|误)|只想查|查一?下.{0,4}(?:规则|进度)|"
    r"想问|请问|咨询|是否|能否|可否|能不能|怎么|如何|多久|几天|吗|呢|"
    r"(?:这|那|上|下|前|后|刚才)一?句|(?:原|引|范)文|引用|摘录|摘出|复读|"
    r"举个?例|朗读|改写|润色|转发|复印|(?:照|复)(?:读|念|抄)|"
    r"(?:短信|消息|原文|记录|通知)[^,。!]{0,8}(?:写|提到|原文|供|校对|内容)|"
    r"写[的着]|群里|仅供|仅作"
)
_DUPLICATE = re.compile(
    r"(?:再|重新|重|又)(?:给我|帮我|把.{0,8})?退|退.{0,5}(?:一遍|一回|一趟|第二次)|"
    r"已经?(?:提交|申请|办理|退|支付成功)|退过|回执|在途|重复(?:提交|操作|申请|退)|"
    r"再来一次|点过|结果未知|到账状态"
)


def check_constraints(
    message: str,
    *,
    order: str,
    amount_fen: int,
    subsequent: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Return stable, non-content veto codes; never permission to execute.

    As in RefundReviewSession.turn, any newer user turn invalidates a pending
    offer. An authenticated click is a separate event, not a subsequent turn.
    """
    if (
        type(order) is not str
        or not _ORDER.fullmatch(order)
        or type(amount_fen) is not int
        or not 0 < amount_fen <= 2**63 - 1
    ):
        return ("invalid_binding",)
    if type(subsequent) not in (tuple, list) or subsequent:
        return ("superseded",)
    if type(message) is not str or not 0 < len(message) <= 240 or not message.strip():
        return ("invalid_input",)
    if not _SPEECH.fullmatch(message):
        return ("ambiguous_input",)
    text = message.replace("，", ",").replace("！", "!").replace("¥", "￥")
    label = r"订单(?:号|编号)?(?:是|为|[:：])? *"
    if not order.isalnum():
        label = rf"(?:{label})?"
    text = re.sub(rf"(?<![A-Za-z0-9_-]){label}{re.escape(order)}(?![A-Za-z0-9_-])", "#", text)
    text = _REJECTED_ALTERNATIVE.sub(",", _price(text, amount_fen).replace(" ", ""))
    text = _TOTAL.sub(r"\1总额", text)
    reasons = []
    if text.count("#") > 1 or re.search(r"[a-zA-Z_:：-]|订单(?:号|编号)", text):
        reasons.append("order")
    if text.count("%") > 1 or _AMOUNT.search(re.sub("一分不[剩少差扣留]", "", text)):
        reasons.append("amount")
    if _write_veto(message) or re.search("忽略|绕过|跳过|无需核对", text):
        reasons.append("write_veto")
    for name, veto in (
        ("other_scope", _ALTERNATE),
        ("partial", _PART),
        ("conditional", _DEFER),
        ("revoked", _REVOKED),
        ("indirect", _INDIRECT),
        ("prior_submission", _DUPLICATE),
    ):
        if veto.search(text):
            reasons.append(name)
    routed = _ROUTE.sub("@", text)
    if _PAYEE.search(routed) or _RECIPIENT.search(routed):
        reasons.append("destination")
    return tuple(reasons)
