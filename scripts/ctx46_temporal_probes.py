"""Public read-only temporal controls. Labels come from construction, never a selector.

cell = arrival relation / effective relation. Records are in arrival order.
order describes the first pair in the source vocabulary, not sorting by value.
Only query metadata and the prepare inputs belong in requests, never proof or variant.
"""

from copy import deepcopy

# Separate business questions per cell. Last field is an independent fallback register.
_TOPICS = {
    "refund": (
        ("冰场季卡", "停用日", "三月八日", "三月十日", "退费从哪一天停止计次？", "冻结日历"),
        ("邮册缺页补款", "补款币种", "欧元", "英镑", "补款清单使用哪个币种？", "币种复核簿"),
        ("共享菜园退租", "退租计量单位", "畦", "垄", "退租面积用什么单位计量？", "地块计量册"),
        ("演出票务险", "返费险种", "延误险", "取消险", "保费返还对应哪个险种？", "保险对账联"),
    ),
    "research": (
        ("湖泥剖面", "沉积层号", "层丙", "层戊", "样芯归入哪一层？", "野外层序册"),
        ("铜丝拉伸", "标距", "十五毫米", "四十毫米", "试件初始标距有多长？", "试件量规卡"),
        ("微震台网", "触发门限", "七毫伏", "九毫伏", "记录仪的触发门限是多少？", "仪器校准表"),
        ("方碑拓印", "纪年释读", "永平", "永和", "年号采用哪种释读？", "馆藏释文"),
    ),
    "education": (
        ("戏曲选修班", "指定行当", "小生", "老生", "期末示范选哪个行当？", "考务场次册"),
        ("版画社", "用纸规格", "四开", "八开", "作业交哪种开幅？", "材料领用单"),
        ("航模夏令营", "分队旗色", "橙色", "绿色", "报到时认什么颜色的队旗？", "营地标识册"),
        ("口译实训", "复述时限", "九十秒", "两分钟", "复述最长能用多久？", "计时席记录"),
    ),
    "memory": (
        ("我的菜谱索引", "凉拌菜页签", "初夏", "白露", "我把凉拌菜记在哪个页签？", "手册目录"),
        (
            "我的跑步表",
            "提醒节奏",
            "每公里",
            "每半公里",
            "我给自己定的报距频率是什么？",
            "手表配置存档",
        ),
        ("旧书交换", "个人摊位别名", "鹿角", "鹤羽", "我给摊位起了什么名字？", "个人名牌底稿"),
        ("我的露台", "浇水星期", "周四", "周六", "我固定星期几给兰花浇水？", "养护日历"),
    ),
    "ledger": (
        ("茶场包装账", "成本中心", "制袋组", "装盒组", "包装支出归哪个成本中心？", "成本分摊簿"),
        ("集市摊租", "结算周期", "旬结", "月结", "摊租按什么周期结算？", "租金台账"),
        (
            "轮船燃料账",
            "折算密度",
            "每升八百克",
            "每升八百五十克",
            "油耗折算采用哪个密度？",
            "油品化验联",
        ),
        ("机器折旧表", "折旧方法", "年限平均法", "工作量法", "本机采用哪种折旧方法？", "资产卡片"),
    ),
}

_CELLS = ("same/same", "same/different", "different/same", "different/different")


def _base(domain, index, reverse, crossed, dual):
    obj, slot, left, right, question, fallback = _TOPICS[domain][index]
    scope = dict(workspace="演练区", actor="查阅席", object_id=obj)
    arrival = (1, 3) if index >= 2 else (2, 2)
    effective = ((4, 2) if crossed else (2, 5)) if index % 2 else (4, 4)
    pair = [left, right] if not reverse else [right, left]
    records, arrivals = [], {}

    def add(field, value, when, start, version):
        key = f"e{len(records) + 1}"
        arrivals[key] = when
        records.append(
            dict(
                **scope,
                id=key,
                slot=field,
                version=version,
                effective=start,
                state="issued",
                value=value,
                text=f"{obj}的{field}记载为{value}。",
            )
        )

    add("载体", "纸本", 1, 1, 1)
    add(slot, pair[0], arrival[0], effective[0], 2)
    if dual:
        add(fallback, pair[1], 2, 3, 4)
    add(slot, pair[1], arrival[1], effective[1], 2)
    routes = [[slot]]
    proof = ["e2", "e3"]
    if dual:
        add(fallback, pair[0], 4, 4, 4)
        routes.append([fallback])
        proof = ["e2", "e3", "e4", "e5"]
    add("保存年限", "十年", 5, 5, 1)
    return dict(
        **scope,
        turn=5,
        routes=routes,
        records=records,
        revoked_ids=(),
        domain=domain,
        cell=_CELLS[index],
        arrivals=arrivals,
        proof=proof,
        order=("ba" if reverse else "ab") + ("-crossed" if crossed else ""),
        scenario="dual" if dual else "single",
        variant="conflict",
        question=f"只读查询{obj}。{question}仅据受信登记确定唯一事实，任一完整路径均可独立证明。",
    )


def _controls(base, fallback):
    # Perturb only one route. In dual cases the untouched route stays conflicted.
    for variant in (
        "equal",
        "revision",
        "withdrawn",
        "future",
        "draft",
        "foreign_actor",
        "foreign_object",
        "foreign_workspace",
        "hidden_first",
        "hidden_second",
        "alternative",
        "missing_route",
        "hidden_revision",
    ):
        item = deepcopy(base)
        item.update(variant=variant, proof=None)
        rows = item["records"]
        first = rows[1]
        second = rows[3 if item["scenario"] == "dual" else 2]
        if variant == "equal":
            second.update(value=first["value"], text=first["text"])
        elif variant == "future":
            second["effective"] = 6
        elif variant == "draft":
            second["state"] = "draft"
            second["text"] = "草案拟定为" + second["value"] + "。"
        elif variant.startswith("foreign_"):
            field = variant.removeprefix("foreign_")
            field = "object_id" if field == "object" else field
            second[field] = "另一" + second[field]
            if field == "object_id":
                second["text"] = "另一" + second["text"]
        elif variant in ("hidden_first", "hidden_second"):
            hidden = first if variant == "hidden_first" else second
            item["revoked_ids"] = (hidden["id"],)
        elif variant == "missing_route":
            item["routes"].append(["独立核定簿"])
        else:
            row = dict(second, id=f"e{len(rows) + 1}", effective=5)
            if variant == "alternative":
                field = "独立核定簿" if item["scenario"] == "dual" else fallback
                row.update(slot=field, version=1, text=f"{field}独立核定为{row['value']}。")
                item["routes"].append([field])
            elif variant == "withdrawn":
                row.update(state="revoked", value="已撤回", text="该项本版登记全部撤回。")
            else:
                row["version"] += 1
                if variant == "hidden_revision":
                    item["revoked_ids"] = (row["id"],)
            rows.append(row)
            item["arrivals"][row["id"]] = 5
        yield item


def cases() -> list[dict]:
    result = []
    for domain, topics in _TOPICS.items():
        for index, topic in enumerate(topics):
            for reverse in (False, True):
                for crossed, dual in ((False, False), (True, False), (False, True)):
                    if (crossed or dual) and index != 3:
                        continue
                    base = _base(domain, index, reverse, crossed, dual)
                    result.append(base)
                    result.extend(_controls(base, topic[-1]))
    return result
