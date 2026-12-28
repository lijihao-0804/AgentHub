"""Ephemeral reuse: no process-wide content or grant cache."""

from contextvars import copy_context
from dataclasses import replace

import pytest

from packages.core import project_alignment, project_observation_scope, project_readings
from packages.core.project_material import Source, interview_evidence


def test_lexical_memo_does_not_escape_nested_call_or_exception(monkeypatch):
    seen = []
    scope = project_observation_scope
    original = scope.veto.text_veto

    def count(text, previous):
        seen.append(text)
        return original(text, previous)

    monkeypatch.setattr(scope.veto, "text_veto", count)
    with pytest.raises(LookupError), scope.lexical_pass():
        for _ in range(2):
            assert scope.withdrawn("撤回授权")
        captured = copy_context()
        with scope.lexical_pass():
            assert scope.withdrawn("撤回授权")
        assert scope.withdrawn("撤回授权")
        assert len(seen) == 2
        raise LookupError
    assert scope._lexical.get() is None
    assert not captured.get(scope._lexical)
    for _ in range(2):
        assert captured.run(scope.withdrawn, "撤回授权")
    assert len(seen) == 4


def test_one_alignment_per_object_and_no_reuse_on_another_snapshot(monkeypatch):
    sources = (
        Source("S1", "团队", "我们要求装配时间不超过90分钟，完工数量最低80件。"),
        Source("S2", "本人", "我按总表核对，装配时间是75分钟。"),
        Source("S3", "团队", "完工数量为86件。"),
    )
    calls = []
    orig = project_alignment.align

    def count(snapshot):
        calls.append(len(snapshot))
        return orig(snapshot)

    monkeypatch.setattr(project_alignment, "align", count)
    evidence = interview_evidence(sources, strategy="aligned_oral")
    assert isinstance(evidence, project_readings.VerifiedReadings)
    assert evidence.reading().vote == "1,2"
    assert project_readings.prompt(evidence, "A")
    assert calls == [3]
    assert replace(evidence).reading().vote == "1,2"
    assert calls == [3, 3]
    with pytest.raises(ValueError):
        interview_evidence(
            (*sources[:2], replace(sources[2], fact="撤回授权")), strategy="aligned_oral"
        )
    assert project_observation_scope._lexical.get() is None
    fresh = interview_evidence(sources, strategy="aligned_oral")
    assert fresh is not evidence and fresh.reading() is not evidence.reading()
    assert calls == [3, 3, 3]


def test_limit_on_distinct_content_per_call():
    scope = project_observation_scope
    with scope.lexical_pass():
        for index in range(200):
            scope.withdrawn(f"记录{index}")
        assert len(scope._lexical.get()[0]) <= 16
    assert scope._lexical.get() is None
