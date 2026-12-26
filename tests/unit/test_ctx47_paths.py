"""All examples here are generated, authorized public prefixes."""

from copy import deepcopy

import pytest

from scripts.ctx47_paths import expand


def view(*texts):
    return [dict(kind="source", text=t, id=f"e{i + 1}") for i, t in enumerate(texts)]


def project(rows, n=8):
    before = deepcopy(rows)
    out = expand(rows, target="R88", question="请核对交接点", fits=lambda kept: len(kept) <= n)
    assert before == rows
    assert [e for e in rows if e in out] == out
    return [e["id"] for e in out]


def test_paths_are_bounded_per_invocation_and_preserve_order():
    rows = view(
        "C22 收到长风桥文件", "B77 长风桥上游东坪仓", "R88 检查东坪仓", "M12 东侧门", "R880 西侧门"
    )
    assert project(rows) == ["e1", "e2", "e3"]
    assert project(rows, 2) == ["e2", "e3"]
    assert project(rows, 1) == ["e3"]
    other = view("C22 收到长风桥文件", "R88 检查东坪仓")
    assert project(other) == ["e2"]


def test_shared_words_or_near_identifiers_are_not_independent_roots():
    rows = view("R88 检查东坪仓", "Z77 核算东坪仓", "M39 前往东坪仓", "R880 西侧门")
    assert project(rows) == ["e1"]


@pytest.mark.parametrize(
    "update", [{"tenant": "other"}, {"gold": True}, {"kind": "internal"}, {"text": "a" * 513}]
)
def test_only_projected_fields_and_bounded_text(update):
    rows = view("R88 检查东坪仓", "Z77 核算东坪仓")
    rows[1].update(update)
    with pytest.raises(ValueError):
        project(rows)


def test_duplicate_identity_and_protected_budget():
    rows = view("R88 检查东坪仓", "Z77 核算东坪仓")
    rows[1]["id"] = "e1"
    with pytest.raises(ValueError):
        project(rows)
    protected = view("R88 已核对", "Z77 承诺")
    protected[0]["kind"] = "state"
    with pytest.raises(ValueError):
        project(protected, 0)
