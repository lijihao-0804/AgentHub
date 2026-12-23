"""Classify diagnostic intent in normalized, unquoted Coach requests."""

import re

# Remove only negated instructions. Negative observations ("没有回执") and
# questions about insufficient evidence ("为什么不能证明") are still useful.
_NEGATED = re.compile(
    r"(?:无需|不要|不用|不必|不需要|不想|不要求|请勿|禁止|别(?=再|帮|给|去|做|分析|排查|诊断|定位|判断)|"
    r"(?:不是|并非)(?:要|让你|请你|问|故障排查|排查|诊断)|不做?(?=排查|诊断|分析|定位|追究|讨论|验证))"
    r"[^,;。.!?\n]*"
)
_WRITING = re.compile(
    r"改写|润色|翻译|转述|复述|摘录|起草|拟写|换个说法|措辞|造句|仿写|"
    r"(?:写|编|拟|生成|整理成|改成|总结成).{0,16}(?:信件|邮件|通知|报告|文案|文章|教程|"
    r"标题|故事|短信|周报|话术|提纲|模板|手册|文档|清单|稿子|台词|对话|日记)|"
    r"写(?:一|两|几|[0-9]+)(?:段|篇|封|句|条)|"
    r"(?:怎么|如何|怎样|帮我|替我)(?:(?:委婉|礼貌)地?)?(?:回复|回信|表达|说服)|"
    r"(?:这句|原文|引文|这段话).{0,10}(?:意思|语法|语气|通顺|几个字)"
)
_LOOKUP = re.compile(
    r"^(?:请问|请)?(?:帮我|我想|怎么|如何|怎样)?(?:查询|查看|查一下|查查|列出|导出|显示|打开|统计|给我看)"
    r"(?!.*(?:证明|断定|推断|归因|排查|证实))[^,;。!?\n]*[?。!]?$|"
    r"(?:能否|可以|是否可以|怎么|如何)(?:导出|查看|查询|下载|打印|删除|保存|统计|显示)|"
    r"(?:日志|记录|流水|回执|报告|笔记|手册)(?:在|放在)?哪(?:儿|里)(?:看|找)?[?。!]?$|"
    r"(?:怎么|如何|帮我|请)(?:定位|追踪)(?:我|手机|设备位置|快递|包裹|附近|地址|位置)|"
    r"^(?:请问|请解释|请介绍)?(?:什么是|何谓)|"
    r"(?:诊断|排查|根因分析|混杂因素|因果关系|故障定位)(?:是什么|什么意思|的定义)[?。!]?$"
)
_TRACE = re.compile(
    r"日志|流水|审计|追踪|链路|记录|回执|告警|痕迹|监控|埋点|回调|响应码|状态码|"
    r"返回(?:了)?(?:成功|2[0-9]{2}|ok)|(?a:\b(?:ack|trace|log|logs)\b)"
)
_ATTEMPT = re.compile(
    r"发出|已发|发送(?:了|成功)|提交(?:了|成功)|已提交|已受理|已接收|已入队|入队成功|"
    r"调用成功|请求成功|点击了|触发了|重试了|已投递|请求超时|接口超时|发送端|客户端显示"
)
_EFFECT = re.compile(
    r"生效|完成|成功|执行|收到|送达|落库|写入|到账|扣款|扣费|发放|消费|处理|提交|"
    r"达成|下游|对端|接收方|实际发生|发生了几次|重复"
)
_INFERENCE = re.compile(
    r"证据(?:是否)?(?:够|充分|不足)|证明|证实|断定|推断|推导出|认定|判定|确定|据此|能(?:否)?说明|说明了什么|"
    r"意味着|代表|等于|等同|足以|凭什么|推知|得出|推出|判断|确认"
)
_EFFECT_QUESTION = re.compile(
    r"是否|能否|真的|真能|实际|到底|究竟|一定|必然|了吗|有没有|算不算|是不是|怎么知道"
)
_ACTION_CHECK = re.compile(
    r"(?:确认|判断|验证|知道|核实|如何|怎么|是否|凭什么).{0,24}(?:生效|起作用|实际执行|真正执行|真的执行)|"
    r"(?:生效|起作用|实际执行|真正执行).{0,16}(?:确认|判断|验证|证明|核实)"
)
_INVESTIGATE = re.compile(
    r"排查|溯源|诊断|根因|查明|查因|归因|复现(?:问题|故障|异常|错误|现场)|"
    r"(?:如何|怎样|怎么|帮我|请)(?:逐步|进一步|快速|独立)?(?:定位|复现|排除故障|找原因)|"
    r"(?:收集|采集|补充|核对|需要|缺少|还缺|哪些|什么|什么样的)证据|"
    r"哪些观测.{0,6}(?:区分|排除|验证)|"
    r"(?a:\b(?:diagnose|troubleshoot|reproduce)\b)"
)
_SYMPTOM = re.compile(
    r"出了问题|的问题|故障|异常|报错|失败|出错|超时|卡住|卡顿|崩溃|死锁|变慢|下降|上升|波动|"
    r"变差|提升|降低|升高|退化|突增|骤降|不一致|不生效|没生效|丢失|重复执行"
)
_QUESTION = re.compile(
    r"为什么|为何|怎么回事|什么原因|原因是什么|怎么办|哪里出错|(?:怎么|如何)查(?!看|询)|"
    r"(?:怎么|如何|怎样)(?:判断|验证|确认|区分|设计|建立|设置)|"
    r"分清|区分开|排除|检验|是否由|能否归|导致的[?吗]"
)
_CONTROLS = re.compile(
    r"新旧|两个版本|(?:变更|上线|升级|改动|优化|切换|发布)前后|对照组|对照实验|灰度|"
    r"独立(?:基线|基准)|混杂|控制变量|单独影响|同时(?:改|换)|一起升级|"
    r"(?:两|多|不同|竞争|其他|其它)种?(?:解释|因素|原因|假设)|各自的?影响"
)
_ALTERNATIVES = re.compile(r"还是|或是|而非|而不是|抑或|分别导致|分清|另一个解释|也可能是")


def diagnosis_kind(request: str) -> str | None:
    """Select evidence boundaries before generic debugging advice."""
    if not isinstance(request, str) or not request:
        return None
    text = _NEGATED.sub("", request)
    if not text or _WRITING.search(text) or _LOOKUP.search(text):
        return None
    investigate = _INVESTIGATE.search(text)
    symptom = _SYMPTOM.search(text)
    question = _QUESTION.search(text)
    inference = _INFERENCE.search(text)
    controls = _CONTROLS.search(text)
    alternatives = _ALTERNATIVES.search(text)
    # An experimental contrast still needs controls when the data come from logs.
    distinguish = re.search(r"(?:如何|怎样|怎么|逐一|分别)区分.{0,10}(?:原因|因素|解释|可能)", text)
    if (
        distinguish
        or controls
        and (investigate or question or inference or (symptom and alternatives))
    ):
        return "comparison"
    if _TRACE.search(text) or _ATTEMPT.search(text):
        if (
            investigate
            or (
                inference
                and re.search(r"能说明什么|说明了什么|证据|几次|多少次|据此|证明什么", text)
            )
            or (_EFFECT.search(text) and (inference or _EFFECT_QUESTION.search(text)))
        ):
            return "incident"
    if alternatives and (investigate or (symptom and (question or inference or "?" in text))):
        return "comparison"
    if _ACTION_CHECK.search(text):
        return "incident"
    if investigate or (symptom and question) or (question and "因果" in text):
        return "investigation"
    return None
