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
    if (
        type(question) is not str
        or len(question) > 240
        or not (query := _QUERY.fullmatch(question.strip(" ")))
    ):
        return None
    claim = _edge(query["claim"])
    if not claim or claim[1] == claim[2]:
        return None
    kind, left, right = claim
    edges = []
    for clause in re.split("[,，;；]", query["facts"]):
        edge = _edge(clause)
        if edge is None or edge[0] != kind:
            return None
        edges.append((edge[1], edge[2]))
    nodes = {x for edge in edges for x in edge}
    if len(edges) > 12 or len(nodes) > 10 or not {left, right} <= nodes:
        return None
    if any(x.isascii() for x in nodes) and not all(x.isascii() for x in nodes):
        return None
    if len({x.casefold() for x in nodes}) != len(nodes):
        return None
    forward = _witness(edges, left, right)
    reverse = _witness(edges, right, left)
    meaning = "更早" if kind == "时间" else "更小"
    prefix = f"按给定严格{kind}顺序核验，<表示{meaning}。"
    if reverse is None:
        if forward is None:
            return prefix + "已知关系本身有环，前提不能同时成立。"
        return prefix + f"反向添边成环，必有{left}<{right}。"
    if forward is None:
        return prefix + f"已知关系强制{right}<{left}，与所问方向相反。"
    relation = "先后" if kind == "时间" else "大小关系"
    return prefix + f"{forward}和{reverse}均满足前提，不能确定两者{relation}。"
