"""Recognize a single term question, optionally grounded in one statement."""

import re
import unicodedata

_TERM = r"[a-z一-鿿][a-z0-9一-鿿]{1,23}"
_ASK = re.compile(
    r"(?:请问|请你?|麻烦你?)?(?:简单|简要|通俗)?(?:解释|说明)?(?:一下)?"
    r"(?P<here>这里的|文中的|其中的|这句话中的)?"
    rf"(?:(?:什么是|什么叫做?)(?P<after>{_TERM})"
    rf"|(?P<before>{_TERM}?)(?P<where>在这里|在文中|在这句话中)?"
    r"(?:是指什么|指的是什么|指什么|是什么意思|是什么|的含义是什么|的定义是什么|有什么用|有何用))"
    r"(?:呢|呀)?"
)
_OTHER_TASK = re.compile(
    r"详细|详解|展开|深入|证明|推导|推理|分析|反例|举例|比较|对比|区别|分别|"
    r"如何|怎么|为何|为什么|是否|能否|如果|假设|假如|否则|前提|成立|必然|"
    r"计算|求解|求出|多少|总共|一共|之和|之差|平均值|最大|最小|复杂度|"
    r"代码|源码|实现|运行|输出|输入|返回值|执行结果|报错|排查|故障|诊断|"
    r"动画|画图|图解|绘制|演示|展示|表格|柱图|柱状图|步骤|组件|可视化|手推|"
    r"本题|这题|题目|题号|力扣|上文|刚才|上一|继续|接着|选区|附件|忽略|"
    r"手算|举个|列举|给出|并给|推演|解释完|然后|对照表|条形图|绘图|"
    r"第?[零一二三四五六七八九十百千0-9]+[道号]?题|(?:lc|leetcode)\d"
)
_BACKGROUND_TASK = re.compile(
    r"(?<![申邀])请(?!求)|解释|说明(?!书)|什么|吗|呢|要求|帮我|帮忙|麻烦|列出|写出|告诉|判断|"
    r"建议|推荐|总结|复述|翻译|改写|检查|验证|回答|列个|描述|指出|推断|算出|求证|"
    r"能不能|可否|为何|几[个次天]|哪[个些种]|(?:^|[,;:])(?:先|再|把|给|求|算|写|做|画|列|用(?!户))"
)
_NOT_TERM = re.compile(
    r"^(?:这|那|它|他|她|其|该|我|你|上述|前面|当前|此|下列|以下|请|用(?!户)|给|让)|"
    r"什么|哪|怎样|以及|和|与|还是|或者|并且|再|顺便|问号|结果|答案|原因|结论|"
    r"条件|方案|办法|方法|建议|影响|风险|优缺点|做法|依据|策略选择|加上|减去|乘以|除以|"
    r"^(?:求出|算出|写出|看一下|并给|再)|[零一二三四五六七八九十百千万\d][加减乘除]|"
    r"应该|需要|必须|能不能|正确|错误|接下来|最后|下一步|另外|例子|"
    r"(?:并|同时|顺带|还)(?:说|讲|解释|举|附|列|写|问|介绍|描述|算|验证|总结|提供|给)"
)


def is_definition_request(text: str) -> bool:
    """Only a complete question qualifies. Never infer a term from previous turns."""
    return definition_term(text) is not None


def definition_term(text: str) -> str | None:
    """Expose the normalized subject so a caller can preserve named exercise routing."""
    if not 1 <= len(text) <= 80 or not text.isprintable():
        return None
    compact = unicodedata.normalize("NFKC", text).casefold().replace(" ", "")
    if _OTHER_TASK.search(compact):
        return None
    compact = re.sub(r"[?。!.]$", "", compact)
    # Prefer a sentence boundary. A comma may belong to reported speech
    # inside that statement, or separate a shorter preamble from the ask.
    parts = re.split(r"[。.]", compact)
    if len(parts) == 1:
        parts = compact.rsplit(",", 1)
    if len(parts) > 2 or not all(parts):
        return None
    background = parts[0] if len(parts) == 2 else ""
    question = re.sub(r'“(\w+)”|「(\w+)」|"(\w+)"', r"\1\2\3", parts[-1])
    match = _ASK.fullmatch(question)
    if not match:
        return None
    term = match["before"] or match["after"]
    if _NOT_TERM.search(term):
        return None
    if len(parts) == 1:
        return None if match["here"] or match["where"] else term
    # A separate instruction, a value expression or an unrelated sentence
    # cannot confer a short-answer preference on the final clause.
    if (
        not 3 <= len(background) <= 60
        or not re.fullmatch(r'[a-z0-9一-鿿“”「」"]+(?:[,;:、][a-z0-9一-鿿“”「」"]+)*', background)
        or _BACKGROUND_TASK.search(background)
    ):
        return None
    if term.isascii():
        return term if re.search(rf"(?<![a-z0-9]){term}(?![a-z0-9])", background) else None
    return term if term in background else None
