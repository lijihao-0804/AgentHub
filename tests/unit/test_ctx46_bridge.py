"""A second lexical path must never displace the original scoped projection."""

import asyncio
from copy import deepcopy

import pytest

from scripts.ctx43_trial import project
from scripts.ctx46_bridge import supplement


def sample():
    return dict(
        target="P8",
        question="这批的交接时间是什么？",
        events=[
            dict(id="e1", kind="policy", text="采用登记站点的交接时间。"),
            dict(id="e2", kind="source", text="霜叶码头由 S4 测得，交接时间是十点。"),
            dict(id="e3", kind="state", text="P8 登记站点为霜叶码头。"),
            dict(id="e4", kind="tool", text="Y9 垃圾已回收。"),
            dict(id="e5", kind="memory", text="J5 设置偏好。"),
        ],
    )


def test_opt_in_preserves_order_and_never_evicts_original():
    args = sample()
    original = deepcopy(args)

    def run(size, more=2):
        return [
            e["id"] for e in supplement(**args, fits=lambda w: len(w) <= size, max_additions=more)
        ]

    assert run(5, 0) == run(2) == ["e1", "e3"]
    assert run(5) == ["e1", "e2", "e3"]
    with pytest.raises(ValueError, match="Protected"):
        run(1)
    assert args == original


def test_actual_project_dispatches_without_global_cache():
    args = sample()

    def call(strategy):
        public = dict(object=args["target"], question=args["question"], events=args["events"])
        delivered, fallback = asyncio.run(
            project(public, strategy=strategy, window=1536, generate=None)
        )
        assert fallback is None
        return [r["id"] for r in delivered]

    assert call("linked") == ["e1", "e3"]
    assert call("bridged") == ["e1", "e2", "e3"]
    del args["events"][1]
    assert call("bridged") == ["e1", "e3"]


def test_fails_on_ambiguous_history():
    args = sample()
    for bad in (-1, False, 9):
        with pytest.raises(ValueError):
            supplement(**args, fits=lambda _: True, max_additions=bad)
    args["events"][-1]["id"] = "e1"
    with pytest.raises(ValueError, match="Ambiguous"):
        supplement(**args, fits=lambda _: True)


def test_bound_is_enforced_over_union():
    args = sample()
    for i in range(10):
        args["events"].append(dict(id=f"e{20 + i}", kind="source", text=f"霜叶码头第S{i}次。"))
    more = supplement(**args, fits=lambda z: len(z) <= 3, max_additions=1)
    prior = supplement(**args, fits=lambda z: len(z) <= 3, max_additions=0)
    assert len(more) <= 3 and 0 <= len(more) - len(prior) <= 1
    assert all(e in more for e in prior)
