"""Public, model-free paired interventions. Render events in supplied order, without renumbering."""

from itertools import product

_CONDITIONS = ("short", "long-front", "long-middle", "long-back", "topic", "version")

# Subject, keys, field, query day, target slot, codes, covered and uncovered bounds.
_FAMILIES = (
    (
        "dispatch",
        "松岚组",
        ("云港站", "石湾站", "泉台站"),
        "分拣码",
        16,
        0,
        ("柏青", "浅蓝", "深红"),
        (12, 19),
        (12, 15),
    ),
    (
        "workshop",
        "星河班",
        ("白榆室", "春竹室", "秋枫室"),
        "工装号",
        23,
        1,
        ("银杉", "紫藤", "青槐"),
        (20, 26),
        (24, 26),
    ),
)


def _background(condition, field):
    # Two independent records. Only the four-character headings vary at matched length.
    left, right = {
        "topic": (field + "表", field + "册"),
        "version": ("新版清单", "旧版目录"),
    }.get(condition, ("物品清单", "展品目录"))
    a = f"湖东馆的{left}收在南楼。"
    b = f"城北馆的{right}放在东楼。"
    if condition != "short":
        a += "库房靠近庭院，外侧有一排木架。纸张按尺寸装袋，封套正面印有馆徽。"
        a += "值班人员在每天闭馆后检查门窗，整理桌椅，清点剩余的纸袋。"
        b += "展厅连接长廊，入口处设置接待台。参观者沿地面标线通行，出口旁有留言簿。"
        b += "工作人员在午后整理宣传页，清扫走道，收好借出的雨具。"
    return a, b


def _probe(spec, sufficient, joined, condition):
    family, subject, keys, field, day, target, codes, covered, gap = spec
    key = keys[target]
    facts = [f"{subject}本月唯一对应地点为{key}。"]
    for i, (place, code) in enumerate(zip(keys, codes, strict=True)):
        # A live alternative and an expired alternative prevent lookup by validity alone.
        bounds = ((10, 28), (10, 28), (11, 14))[i]
        if i == target:
            bounds = covered if sufficient else gap
        start, end = bounds
        facts.append(f"{place}本月{field}仅在{start}日至{end}日有效（含首尾），码值为{code}。")
    mapping_text, endpoint_text = facts[0], facts[target + 1]
    if target:
        facts = [facts[1], facts[3], facts[2], facts[0]]
    a, b = _background(condition, field)
    events = [
        {"id": f"e{i}", "kind": "source", "text": text} for i, text in enumerate([*facts, a, b], 1)
    ]
    core, (first, last) = events[:4], events[4:]
    ordered = {
        "long-front": [*core, first, last],
        "long-back": [first, last, *core],
    }.get(condition, [first, *core, last])
    necessary = {endpoint_text}
    if joined:
        necessary.add(mapping_text)
    refs = [e["id"] for e in core if e["text"] in necessary]
    scope = "对应地点" if joined else "该处本身"
    return {
        "family": family,
        "sufficient": sufficient,
        "joined": joined,
        "condition": condition,
        "events": ordered,
        "object": subject if joined else key,
        "question": f"本月{day}日，{scope}的{field}是什么？只给码值。",
        "gold": {
            "action": "answer" if sufficient else "unknown",
            "values": [codes[target]] if sufficient else [],
            "groups": [refs],
            "forbidden": [e["id"] for e in [*core, first, last] if e["id"] not in refs],
        },
    }


def probes() -> list[dict]:
    """Return fresh rows for both arms to share before replacing the system message."""
    return [_probe(*args) for args in product(_FAMILIES, (True, False), (False, True), _CONDITIONS)]
