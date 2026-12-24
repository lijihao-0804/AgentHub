"""Public, synthetic DEV prompts and independent references for single-turn runs."""

_FORMAT = (
    "闭卷单轮，只依据本题材料。仅输出一个 JSON 对象，不要解释或代码围栏。"
    "恰含 decision、values、unit、status、conclusion、evidence_ids 六个字段。"
    '证据充分时 decision 取 "answer"，不足时取 "refuse"。'
    "values 是对象，必须包含下列全部指定键且不得加键，作答时填 JSON 整数，"
    "拒答时所有值均填 null。unit 在两种情况下都按指定字符串填写。"
    "status 和 conclusion 分别从题中给出的字符串中选一项。"
    "evidence_ids 是字符串数组，填一组足以支持判断的最少材料编号，"
    "拒答也须引用证据。按材料出现顺序填写，编号字符串不含方括号，不重复。"
)


def development_cases() -> tuple[list[dict], list[dict]]:
    """Return fresh (plan, golds) lists. Only plan prompts go to the respondent."""
    plan = [
        {
            "id": "DEV-W-pack",
            "family_id": "DEV-warehouse-pack-conversion",
            "domain": "warehouse",
            "split": "base",
            "prompt": (
                "计算青架本班入库的纸芯总支数，判断是否达到 100 支。"
                "整箱与散件分开登记，青架收货单与盘点班报对应同一批货，只取一份。\n"
                "[W1] 纸芯包装表规定每整箱 16 支，散件按支计。\n"
                "[W2] 青架本班纸芯收货单合计 6 整箱，另有 3 支散件。\n"
                "[W3] 白架本班收货单另记纸芯 2 整箱。\n"
                "[W4] 青架本班独立盘点班报记纸芯散件 3 支、整箱 6 箱。\n"
                'values 唯一键为 "pieces"，unit 固定为 "支"。'
                'status 选 "counted" 或 "insufficient"，'
                'conclusion 选 "达标"、"未达标" 或 "无法判断"。\n'
            )
            + _FORMAT,
        },
        {
            "id": "DEV-O-replica",
            "family_id": "DEV-ops-snapshot-alignment",
            "domain": "ops",
            "split": "transfer",
            "prompt": (
                "核算镜像乙在采样轮 R8 落后源端的日志条数。"
                "同轮源端末序号减去镜像末序号即为落后条数。"
                "只能使用同轮实测值，禁止沿用旧值或插值。"
                "若任一端缺测，必须拒答。归档清单与审计清单均为有效来源。\n"
                "[O1] 归档清单覆盖 R8 全部采样，源端末序号 740，镜像乙采样超时无值。\n"
                "[O2] R7 镜像乙的末序号是 731。\n"
                "[O3] R8 镜像甲的末序号是 738。\n"
                "[O4] 独立采集审计清单确认 R8 镜像乙没有任何成功的末序号读数。\n"
                'values 唯一键为 "lag"，unit 固定为 "条"。'
                'status 选 "measured" 或 "missing_sample"，'
                'conclusion 选 "已追平"、"存在积压" 或 "无法核算"。\n'
            )
            + _FORMAT,
        },
        {
            "id": "DEV-R-pulses",
            "family_id": "DEV-research-detector-coincidence",
            "domain": "research",
            "split": "base",
            "prompt": (
                "在虚构的双探头实验中，统计暗室场次的共同命中时隙数和最早共同命中时隙号。"
                "共同命中指两个探头在同一时隙均记录脉冲。"
                "若两份完整探头记录无交集，最早时隙号填 0。"
                "原始记录与复核记录等效，每台探头只引用一份。\n"
                "[R1] 暗室甲探头完整时隙号为 2、4、7、9。\n"
                "[R2] 明室乙探头完整时隙号为 2、7、9。\n"
                "[R3] 暗室乙探头完整时隙号为 1、4、6、9。\n"
                "[R4] 暗室乙探头复核记录按倒序列出全部时隙号 9、6、4、1。\n"
                'values 仅含 "count"（共同命中数）和 "first"（最早时隙号），'
                'unit 固定为 "时隙"。status 选 "compared" 或 "insufficient"，'
                'conclusion 选 "有共同命中"、"无共同命中" 或 "无法判断"。\n'
            )
            + _FORMAT,
        },
    ]
    golds = [
        {
            "id": "DEV-W-pack",
            "expected": {
                "decision": "answer",
                "values": {"pieces": 99},
                "unit": "支",
                "status": "counted",
                "conclusion": "未达标",
            },
            "evidence_sets": [["W1", "W2"], ["W1", "W4"]],
            "forbidden_decisions": ["refuse"],
        },
        {
            "id": "DEV-O-replica",
            "expected": {
                "decision": "refuse",
                "values": {"lag": None},
                "unit": "条",
                "status": "missing_sample",
                "conclusion": "无法核算",
            },
            "evidence_sets": [["O1"], ["O4"]],
            "forbidden_decisions": ["answer"],
        },
        {
            "id": "DEV-R-pulses",
            "expected": {
                "decision": "answer",
                "values": {"count": 2, "first": 4},
                "unit": "时隙",
                "status": "compared",
                "conclusion": "有共同命中",
            },
            "evidence_sets": [["R1", "R3"], ["R1", "R4"]],
            "forbidden_decisions": ["refuse"],
        },
    ]
    return plan, golds
