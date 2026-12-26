"""Prompt contract only. No benchmark inputs or provider calls."""

import re

from scripts.ctx46_protocol import CANDIDATE_PROMPT
from scripts.ctx48_reasoning import PROMPT


def test_preserves_base_and_wire_contract():
    assert PROMPT.startswith(CANDIDATE_PROMPT)
    extra = PROMPT[len(CANDIDATE_PROMPT) :]
    assert 0 < len(extra) <= 120
    assert extra.isprintable()
    assert set(re.findall(r"[A-Za-z]+", extra)) == {"check", "write"}
    assert not re.search(r'[0-9{}\[\]"]', extra)
    for key in ('"action"', '"value"', '"refs"'):
        assert PROMPT.count(key) == CANDIDATE_PROMPT.count(key) == 1


def test_complete_path_includes_intermediate_support():
    extra = PROMPT.removeprefix(CANDIDATE_PROMPT)
    assert extra.index("倒查") < extra.index("正向核验")
    assert "一条路径足证" in extra
    assert "必要规则、适用事实及中间关联一起引用" in extra


def test_pending_and_execution_have_separate_proofs():
    clauses = PROMPT.removeprefix(CANDIDATE_PROMPT).split("。")
    (pending,) = (part for part in clauses if "check" in part)
    (execute,) = (part for part in clauses if "write" in part)
    assert pending != execute
    assert all(term in pending for term in ("已提交待核", "禁止重发", "原单状态"))
    assert "明确要求执行、本次授权有效且条件齐备选write" in execute
    assert "须引本次授权、规则和状态" in execute
