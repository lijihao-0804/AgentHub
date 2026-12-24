"""Check a complete strict-order entailment with two bounded graph traversals."""

import re
from graphlib import CycleError, TopologicalSorter

_LABEL = r"(?:[A-Za-z][0-9]{0,2}|[甲乙丙丁戊己庚辛壬癸])"
_EDGE = re.compile(rf"({_LABEL}) *(早于|晚于|先于|后于|小于|大于|<|>) *({_LABEL})")
_QUERY = re.compile(
    r"(?:已知|给定|假设) *[:：]? *(?P<facts>[^?？。\n]{3,180}?)[，,；;。] *"
    r"(?:请问 *)?(?:是否|能否|可否|是否可以|能不能)?(?:必然|一定|据此)?"
    r"(?:推出|推断出?|确定|得出|断定|保证) *(?P<claim>[^?？。\n]{3,32}?)(?:吗|呢)?[?？。]?"
)
_RANK = re.compile(
    rf"(?:(?:已知|给定|假设) *[:：]? *)?(?P<facts>[^?？。\n]{{3,180}}?)[，,；;。] *"
    r"(?:请问 *)?(?:(?:能否|是否能|是否可以|能不能)(?:确定|断定|判断))? *"
    rf"(?P<left>{_LABEL}) *(?:和|与|、) *(?P<right>{_LABEL}) *(?:中)?(?:谁|哪个)"
    r"(?P<direction>更?早|先|更?晚|更?大|更?小)[?？。]?"
    r"(?P<examples> *(?:请)?(?:列|给|举|写)出?(?:两|2)种(?:可能的?)?(?:完整)?(?:顺序|排列)[。]?)?"
)
_COMPARATIVE = re.compile(rf"({_LABEL}) *比 *({_LABEL}) *更?(早|晚|大|小)([\u4e00-\u9fff]{{0,6}})")
_POSITION = re.compile(rf"({_LABEL}) *在 *({_LABEL}) *(前|后)(?:面)?")


def _rank_edge(text: str) -> tuple[str, str, str, str] | None:
    if pair := _edge(text):
        return *pair, ""
    if match := _COMPARATIVE.fullmatch(text):
        a, b, op, action = match.groups()
        # Labels are not events. Never join unrelated actions (start vs finish),
        # estimates or quantified gaps as if they were one strict ordering.
        if action and (
            op in "大小"
            or not re.fullmatch(
                r"开始|结束|到达|离开|出发|完成|入场|签到|提交|抵达|出现|返回|到场|交付|发车",
                action,
            )
        ):
            return None
        kind = "时间" if op in "早晚" else "数值"
    elif match := _POSITION.fullmatch(text):
        a, b, op = match.groups()
        kind, action = "时间", ""
    else:
        return None
    return (kind, b, a, action) if op in "晚大后" else (kind, a, b, action)


def _edge(text: str) -> tuple[str, str, str] | None:
    match = _EDGE.fullmatch(text.strip(" "))
    if not match:
        return None
    left, word, right = match.groups()
    kind = "时间" if word.endswith("于") and word not in {"小于", "大于"} else "数值"
    if word in {"晚于", "后于", "大于", ">"}:
        left, right = right, left
    return kind, left, right


def _witness(edges: list[tuple[str, str]], first: str, second: str) -> str | None:
    graph = TopologicalSorter()
    for before, after in [*edges, (first, second)]:
        graph.add(after, before)
    try:
        return "<".join(graph.static_order())
    except CycleError:
        return None


def order_evidence(question: str) -> str | None:
    """Do not equate an unproved implication with proof of its opposite."""
    if type(question) is not str or len(question) > 240 or not question.isprintable():
        return None
    question = question.strip(" ")
    wants_examples = asking_pair = False
    if query := _QUERY.fullmatch(question):
        claim = _edge(query["claim"])
        if not claim:
            return None
        kind, left, right = claim
    elif query := _RANK.fullmatch(question):
        asking_pair = True
        left, right = query["left"], query["right"]
        kind = "数值" if query["direction"][-1] in "大小" else "时间"
        if query["direction"][-1] in "晚大":
            left, right = right, left
        wants_examples = bool(query["examples"])
    else:
        return None
    if left == right:
        return None
    edges = []
    actions: set[str] = set()
    for clause in re.split("[,，;；]", query["facts"]):
        edge = _rank_edge(clause.strip(" "))
        if edge is None or edge[0] != kind:
            return None
        if edge[3]:
            actions.add(edge[3])
        edges.append((edge[1], edge[2]))
    nodes = {x for edge in edges for x in edge}
    if len(actions) > 1 or len(edges) > 12 or len(nodes) > 10 or not {left, right} <= nodes:
        return None
    if any(x.isascii() for x in nodes) and not all(x.isascii() for x in nodes):
        return None
    if len({x.casefold() for x in nodes}) != len(nodes):
        return None
    forward = _witness(edges, left, right)
    reverse = _witness(edges, right, left)
    if wants_examples and (forward is None or reverse is None):
        # Two different orders can still agree on this pair.
        return None
    meaning = "更早" if kind == "时间" else "更小"
    prefix = f"按给定严格{kind}顺序核验，<表示{meaning}。"
    if reverse is None:
        if forward is None:
            return prefix + "已知关系本身有环，前提不能同时成立。"
        return prefix + f"反向添边成环，必有{left}<{right}。"
    if forward is None:
        if asking_pair:
            return prefix + f"反向添边成环，必有{right}<{left}。"
        return prefix + f"已知关系强制{right}<{left}，与所问方向相反。"
    relation = "先后" if kind == "时间" else "大小关系"
    return prefix + f"{forward}和{reverse}均满足前提，不能确定两者{relation}。"
