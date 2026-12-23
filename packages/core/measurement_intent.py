"""Pure, bounded classification of requests to check a reported measurement."""

import re

_SOURCE = re.compile(r"原始|明细|逐条|逐笔|逐个|分组|各个|每个|每[组班店批类台]|样本|汇总")
_STAT = re.compile(
    r"平均|均值|比例|比率|率|分位|中位数|标准差|合计|占比|指标|总量|加权|"
    r"(?i:(?<![a-z0-9])p(?:[1-9][0-9]?|100)(?:[.]\d+)?(?![a-z0-9]))"
)
_AUDIT = re.compile(r"验证|核[实对算]|复[核算]|重算|如何判断|怎么判断|怎样判断|是否真的")
_OTHER = re.compile(
    r"证明|反例|推导|详[细尽]|逐步|深入|穷举|举例|列举|代码|实现|写出|推算|算出|算一[下算]|"
    r"多少|几倍|求值|哪[个种]|根因|区分|归因|排查|排除|诊断|设计|[+*/×÷=]|"
    r"至少|至多|最多|最少|概率|[-+]?\d+(?:[.]\d+)?\s*(?:%|‰|倍)|"
    r"(?i:\b(?:calculate|compute|derive|prove|explain|compare)\b)"
)


def measurement_audit(text: str) -> bool:
    """A method for checking raw observations, not a numerical or causal proof."""
    return bool(
        16 <= len(text) <= 500
        and _SOURCE.search(text)
        and _STAT.search(text)
        and _AUDIT.search(text)
        and not _OTHER.search(text)
    )
