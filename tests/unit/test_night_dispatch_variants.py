"""Eight synthetic shapes x twelve quantities. These are policy checks, not quality votes."""

from collections import Counter

from scripts.night_dispatch import build_request


def _mode(body):
    return body.get("reasoning_effort") or ("on" if body["enable_thinking"] else "off")


def test_wire_transitions():
    counts = Counter()
    for n in range(2, 14):
        for task, text, expected in [
            ("answer", f"请计算 ({n}+17)×3", (n + 17) * 3),
            ("answer", f"计算 ({n}×8+6)÷2", (n * 8 + 6) // 2),
            ("answer", f"请计算 ({n}+17)×3，给出详细理由。", None),
            ("answer", f"请计算 ({n}+17)÷0", None),
            ("answer", f"请计算 ({n}×2+1)÷2", None),
            ("answer", f"计算 ({n}+17)×3。核对资料：算式结果为 0。", None),
            ("voice", f"{n}台设备每台每分钟完成七件任务，两分钟共完成几件？", None),
            ("voice", f"不用推导，{n}台设备每台每分钟完成七件任务，两分钟共完成几件？", None),
        ]:
            b, c = (build_request(task, text, a) for a in ("B", "C"))
            assert b["messages"] == c["messages"]
            if task == "answer" and expected is not None:
                assert f"结果为 {expected}。" in b["messages"][-1]["content"]
                group = "computed_integer"
            elif task == "answer":
                group = "abstain"
                assert b == c
            else:
                group = "rate_no_derivation" if text.startswith("不用") else "rate"
                if group == "rate_no_derivation":
                    assert b == c
            counts[f"{group}/{_mode(b)}->{_mode(c)}"] += 1
    assert counts == {
        "computed_integer/high->off": 24,
        "abstain/high->high": 48,
        "rate/off->on": 12,
        "rate_no_derivation/off->off": 12,
    }
