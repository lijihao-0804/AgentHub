"""Pure, bounded classification of requests to check a reported measurement."""

import re

_SOURCE = re.compile(r"原始|明细|逐条|逐笔|逐个|分组|每[组班店批类]|样本|汇总")
_GROUP = re.compile(r"各个|每个|每台")
_RATE = re.compile(r"比例|占比|率")
_SPECIFIC_RATE = re.compile(r"比例|占比|(?<![功效频])率")
_STAT = re.compile(
    r"平均|均值|分位|中位数|标准差|合计|指标|总量|加权|"
    r"(?i:(?<![a-z0-9])p(?:[1-9][0-9]?|100)(?:[.]\d+)?(?![a-z0-9]))"
)
_COUNT = re.compile(
    r"绝对[数量]|计数(?!据)|数量|总[数量额]|总[\u4e00-\u9fff]{1,2}[量额]|[人次件笔条户]数|"
    r"(?:总[\u4e00-\u9fff]{1,3}|数)(?:也|都)?(?:增|降|上升|下降|减少|扩大|不同|变|更多|更少)"
)
_BASE = re.compile(r"分母|基数|样本量|统计口径|统计天数|(?:观察|统计|采样)(?:窗口|时段|周期)")
_PERIOD = re.compile(
    r"前后|两期|同期|同比|环比|两个时[段期]|昨天.{0,12}今天|"
    r"(?:上|前|去)[个一]?[期周月年季].{0,16}(?:本|这|当|今|下)[个一]?[期周月年季]"
)
_JUDGMENT = re.compile(r"如何判断|怎么判断|怎样判断|是否真的")
_CHECK_CHANGE = re.compile(
    r"核[实算查验]|复[核算查]|重算|验证|核对(?=$|[？?。]|.{0,8}(?:记录|口径|变化|数|率|量))|"
    r"(?:如何|怎么|怎样)(?:查|检查|比较)|从哪.{0,3}查|(?:该|要)查什么|"
    r"(?:先|要|该)看哪些(?:数据|记录|指标)|(?:能(?:否|不能)?|可以)(?:直接)?比(?:较|吗)|是否可比|"
    r"(?:判断|说明|确认|认定).{0,20}(?:可比|能不能比|改善|变[化好差高低]|提高|下降|上升|更好|真实)"
)
_OTHER = re.compile(
    r"证明|反例|推导|详[细尽]|逐步|深入|穷举|举例|列举|代码|实现|写出|推算|算出|算一[下算]|"
    r"多少|几倍|求值|哪[个种]|根因|区分|归因|排查|排除|诊断|设计|[+*/×÷=]|"
    r"至少|至多|最多|最少|概率|[-+]?\d+(?:[.]\d+)?\s*(?:%|‰|倍)|"
    r"导致|造成|为什么|为何|编程|写.{0,6}(?:程序|脚本|循环)|函数|语法|越界|溢出|复杂度|"
    r"数据竞争|死锁|编译|遍历|数组|二叉树|单元测试|"
    r"(?i:\b(?:calculate|compute|derive|prove|explain|compare)\b)"
)


def measurement_audit(text: str) -> bool:
    """A method for checking raw observations, not a numerical or causal proof."""
    if not 16 <= len(text) <= 500 or _OTHER.search(text):
        return False
    rate = bool(_RATE.search(text))
    statistic = bool(_STAT.search(text))
    source = bool(_SOURCE.search(text))
    # A generic quantifier and words such as 效率 or 功率 need more context.
    group_stat = bool(_GROUP.search(text) and (statistic or _SPECIFIC_RATE.search(text)))
    source_stat = source and (statistic or rate)
    if source_stat and _JUDGMENT.search(text):
        return True
    if (source_stat or group_stat) and "核对" in text:
        return True
    # Without raw data, require a question about comparability itself. A
    # time reference and a headcount alone can also describe an everyday task.
    if not _CHECK_CHANGE.search(text):
        return False
    count = bool(_COUNT.search(text))
    return bool(
        (count and rate)
        or (_BASE.search(text) and (count or rate or "分子" in text))
        or ((source or _PERIOD.search(text)) and (count or rate or statistic))
        or group_stat
    )
