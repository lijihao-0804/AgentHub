"""Hand-labelled development questions for choosing a public teaching example.

Pass only input_text and the optional current page problem_id to the selector.
Keep id and expected with the evaluator. None in expected means text only,
including when clarification is needed. These cases do not score the answer,
step calculations or the teaching quality of the selected view.
"""

# Stable, opaque IDs. Each question is an independent conversation.
_CASES = (
    ("q01", "明明先写入的是键 1，刚读过它再写新键，怎么反而把键 2 挤掉了？", 146, "lru_cache"),
    (
        "q02",
        "在升序数组里找一个数，每次和中间的数比较后，剩下的范围怎么变？",
        None,
        "binary_search",
    ),
    ("q03", "无重复字符的最长子串，时间复杂度是多少？只回一句话就好。", 3, None),
    ("q04", "把零都挪到末尾时，前面连着好几个零，后面的数要往哪儿写？", 283, "array"),
    ("q05", "单链表整个反过来时，每改完一个指向，剩下那段链表是怎么接上的？", None, "linked_list"),
    ("q06", "我想按层从左到右读二叉树，每一层的节点是怎么排进队列的？", 94, None),
    ("q07", "有几门课互相卡着先修条件，能带我一门门排查为什么最后修不完吗？", 207, "graph"),
    ("q08", "每次能跨一级或两级台阶，能从第一阶开始带我数数每一阶有几种走法吗？", None, "dp"),
    ("q09", "括号这题我没看懂，是要判断配对，还是求最长的那一段？", None, None),
    (
        "q10",
        "找两个数加起来等于目标值时，每读一个数，之前记下的下标是怎么用上的？",
        1,
        "code_trace",
    ),
    ("q11", "LRU 缓存的读写复杂度各是多少？只要文字，不用举例。", 146, None),
    (
        "q12",
        "目标比中间那个数大时，下一轮从哪里开始找？我想跟着算到找到为止。",
        704,
        "binary_search",
    ),
    (
        "q13",
        "找最长的不重复连续子串时，又遇到之前出现过的字母，左边界该怎么动？",
        None,
        "sliding_window",
    ),
    ("q14", "我在做有序数组原地去重，碰到连续三个相同的数时读写位置怎么变？", 26, None),
    (
        "q15",
        "反转整条链表的时候，我总在第二次改指针时丢掉后半段，能带我走一遍吗？",
        206,
        "linked_list",
    ),
    ("q16", "二叉树中序遍历走到最左边后，怎么一步步回到根，再去右边？", None, "tree"),
    ("q17", "课程有先修关系，我需要输出一种完整的选课顺序，能带我排一遍吗？", 210, None),
    ("q18", "爬楼梯时我总把不同顺序算成同一种，前几阶的走法是怎么累加的？", 70, "dp"),
    (
        "q19",
        "判断圆括号和方括号有没有配对时，读到一个右括号，怎么知道该跟谁比？",
        None,
        "stack_queue",
    ),
    ("q20", "这一行为什么要先查再存？我还没贴代码，也不记得是哪道题了。", None, None),
    (
        "q21",
        "按最近使用时间淘汰的缓存满了，读一次旧键再插入新键，先后顺序怎么变？",
        None,
        "lru_cache",
    ),
    ("q22", "我想找有序数组里某个数第一次和最后一次出现的位置，两次查找的边界怎么收？", 704, None),
    (
        "q23",
        "求无重复字符的最长子串时，遇到重复字符后，当前长度和最长长度分别怎么变？",
        3,
        "sliding_window",
    ),
    (
        "q24",
        "数组里所有的零都要移到末尾，还得保留其他数的顺序。能按原顺序挨个处理给我看吗？",
        None,
        "array",
    ),
    ("q25", "我只想把链表中间的一段反过来，头尾两边怎么重新接好？", 206, None),
    ("q26", "中序遍历时，哪些节点还在等左子树走完，哪些已经访问过了？", 94, "tree"),
    (
        "q27",
        "怎么判断有先修要求的课程能不能全修完？能从没有先修课的科目开始推一遍吗？",
        None,
        "graph",
    ),
    ("q28", "爬楼梯每一级都要付费，想算到楼顶最少花多少钱，每一步该记什么？", 70, None),
    ("q29", "几种括号套在一起时，能按字符顺序讲讲还有哪些左括号没配上吗？", 20, "stack_queue"),
    (
        "q30",
        "两数之和要返回两个不同下标，能逐行讲讲查表和记录下标的先后顺序吗？",
        None,
        "code_trace",
    ),
)


def cases() -> list[dict]:
    """Return a fresh batch so a caller can remove labels without changing later runs."""
    return [
        {"id": key, "input_text": question, "problem_id": page, "expected": expected}
        for key, question, page, expected in _CASES
    ]
