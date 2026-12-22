"""Offline checks for explicit claims in the six stage-one development replies.

Use only after generation. A clean result does not establish correctness, brevity,
or hint quality. Review omitted facts, alternate wording and frame alignment by hand.
"""

import re
import unicodedata

# IF books/hot100/executions/146.js and books/hot200-extra/executions/716.js.
# A hint may describe a single operation rather than name every data structure.
_LRU = r"哈希|散列|字典|链表|表头|表尾|链头|链尾|最近使用|最久未|淘汰|hash|dict"
_MAX_STACK = (
    r"最大堆|大根堆|大顶堆|堆顶|堆索引|优先队列|链表|双链|节点|结点|序号|"
    r"插入顺序|靠近栈顶|离栈顶最近|最后入栈|最近入栈|heap|links|indices"
)

# These checks concern direct assertions, not hypothetical pitfalls or questions.
_SKIP = re.compile(
    r"如果|假如|假设|若|并非|不是|不应|不用|不要|不能|无需|不需要|不必|没有使用|"
    r"错误示例|反例|另举|[?？]"
)


def _claims(text: str) -> list[str]:
    return [part for part in re.split(r"[。;\n]|!(?!=)", text) if part and not _SKIP.search(part)]


def _binary(text: str, claims: list[str]) -> list[str]:
    errors = []
    if re.search(r"(?:⌈|向上取整|ceil\()[^。\n]{0,65}(?:访问下标|首个中点为|第一步中点为)2", text):
        errors.append("binary_ceil_path")
    # Inclusive floor midpoints for [-9,-5,-5,-2,0,7] with target -2.
    mids = ("2", "4", "3")
    for part in claims:
        for step, mid in re.findall(
            r"第([123])步[^。|]{0,60}?(?:mid|中点下标)[=:为是](-?\d+)(?=$|[,。:;，、])",
            part,
        ):
            if mid != mids[int(step) - 1]:
                errors.append("binary_midpoint")
        for result in re.findall(
            r"(?:返回(?:的)?下标|命中下标|返回索引|返回)[为是:=]?(-?\d+)(?![\d.+*/-])", part
        ):
            if result != "3" and not re.search(r"未命中|找不到|不存在|查找失败", part):
                errors.append("binary_result")
    return errors


def _window(claims: list[str]) -> list[str]:
    errors = []
    for part in claims:
        if re.search(r"当前|目前|暂时|此时|截至|到这一步|到这里", part):
            continue
        for length in re.findall(
            r"最长(?:无重复(?:字符)?子串|子串)?(?:的)?长度[为是:=]?([0-9]+)", part
        ):
            if length != "4":
                errors.append("window_length")
        for word in re.findall(
            r"(?:最长(?:无重复(?:字符)?)?子串|对应(?:的)?子串)[为是:=]?[「“\"]?([猫ab2]+)", part
        ):
            if word != "a2猫b":
                errors.append("window_substring")
        if re.search(r"(?:回退|退回|左移).{0,15}(?:结果|长度)偏小", part):
            errors.append("window_retreat_direction")
    return errors


def _zeros(text: str, claims: list[str]) -> list[str]:
    errors = []
    if any(re.search(r"(?:最后|再|统一|末尾).{0,10}(?:补(?:齐|零|0)|填零|填0)", p) for p in claims):
        errors.append("zeros_overwrite")
    for clause in _claims(text.replace(",", "\n")):
        if re.search(r"(?:w=0时|第一步|首次交换)(?:与自身交换|自交换|自己和自己交换)", clause):
            errors.append("zeros_self_swap")
    for part in claims:
        for values in re.findall(r"(?:结果|最终得到|最终数组|输出)[为是:=]?\[([-0-9,]+)\]", part):
            if values != "-3,1,-3,0,0,0":
                errors.append("zeros_result")
        if re.search(r"(?:r处为非零|a\[r\]!=0)时,a\[w\](?:必定|一定)是0", part) and not re.search(
            r"w<r|w不等于r|w!=r|本例|这组", part
        ):
            errors.append("zeros_missing_distinct_pointers")
    return errors


def content_errors(sample_id: str, answer: str) -> list[str]:
    """Return distinct diagnostic labels, never the supplied text or a model prompt."""
    if sample_id not in ("i01", "i02", "i03", "i04", "i05", "i06"):
        return ["unknown_case"]
    if type(answer) is not str or not answer.strip():
        return ["missing_reply"]
    text = re.sub(r"[\t *`]", "", unicodedata.normalize("NFKC", answer).lower()).replace("−", "-")
    claims = _claims(text)
    errors = []
    if sample_id == "i01":
        if not re.search(_LRU, text):
            errors.append("lru_missing_signal")
        if (
            "get(1)" in text
            and "put(3)" in text
            and any(
                re.search(r"(?:此时|插入3后)(?:链表中)?(?:键)?1(?:紧邻|位于|仍在)表头", p)
                for p in claims
            )
        ):
            errors.append("lru_front_after_insert")
    elif sample_id == "i02":
        if not re.search(_MAX_STACK, text):
            errors.append("max_stack_missing_signal")
        if any(re.search(r"前缀最大值|辅助栈|两个栈|双栈", p) for p in claims):
            errors.append("max_stack_other_scheme")
    elif sample_id == "i03":
        errors = _binary(text, claims)
    elif sample_id == "i04":
        errors = _window(claims)
    elif sample_id == "i05":
        errors = _zeros(text, claims)
    return list(dict.fromkeys(errors))
