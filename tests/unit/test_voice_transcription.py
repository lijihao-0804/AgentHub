import json
from functools import cache
from itertools import product

import pytest

from packages.evaluation.voice_transcription import score_transcript


def test_normalization_and_lexical_evidence():
    result = score_transcript("ＴＣＰ，线程池不重试３次。", "t c p 线 程 池，不重试 3 次!")
    assert result["available"] and result["cer"] == 0
    assert result["term_matches"] == 3
    for key in ("term", "number", "negation"):
        assert result[f"{key}_recall"] == 1
        assert result[f"{key}_changed"] is False


@pytest.mark.parametrize(
    ("reference", "actual", "probe"),
    [
        ("线程协作", "县城协作", "term"),
        ("转义字符", "转移字符", "term"),
        ("TCP/IP", "UDP/IP", "term"),
        ("C++", "C#", "term"),
        ("Redis", "RedisX", "term"),
        ("延迟1.5秒", "延迟15秒", "number"),
        ("命中率90%", "命中率90", "number"),
        ("偏移-3", "偏移3", "number"),
        ("等待三十秒", "等待十三秒", "number"),
        ("先2后4", "先4后2", "number"),
        ("不会重试", "会重试", "negation"),
        ("不能不提交", "不能提交", "negation"),
        ("从未提交", "曾提交", "negation"),
        ("先不读再写", "先读再不写", "negation"),
        ("do not commit", "do commit", "negation"),
    ],
)
def test_sensitive_differences(reference, actual, probe):
    result = score_transcript(reference, actual)
    assert result["cer"] > 0
    assert result[f"{probe}_changed"] is True
    assert result[f"{probe}_recall"] < 1


def test_occurrences_and_additions():
    result = score_transcript("线程和线程", "线程和县城")
    assert result["term_reference"] == 2
    assert result["term_actual"] == result["term_matches"] == 1
    assert result["term_recall"] == 0.5
    result = score_transcript("允许", "不允许")
    assert result["negation_changed"] is True
    assert result["negation_recall"] is None
    assert result["number_changed"] is result["term_recall"] is None
    result = score_transcript("1 5", "15")
    assert result["cer"] == 0 and result["number_changed"]


@pytest.mark.parametrize("missing", ["", " ？！", None, 123, "测" * 2049])
def test_unavailable_is_not_silence_or_success(missing):
    for pair in ((missing, "缓存"), ("缓存", missing), (missing, missing)):
        result = score_transcript(*pair)
        assert result["available"] is False
        assert all(v is None for k, v in result.items() if k not in ("version", "available"))
        json.dumps(result, allow_nan=False)


def test_output_is_content_free_and_does_not_grade():
    result = score_transcript("内部标识ABC123", "内部标识ABC124")
    encoded = json.dumps(result, ensure_ascii=False, allow_nan=False)
    assert "内部" not in encoded and "abc" not in encoded.lower()
    assert all(
        type(v) in (int, float, bool, type(None)) for k, v in result.items() if k != "version"
    )
    assert not any("pass" in k or "grade" in k or "quality" in k for k in result)


def test_edit_counts_and_unclipped_cer():
    result = score_transcript("甲", "甲乙丙丁")
    assert result["insertions"] == result["cer"] == 3
    assert score_transcript("甲乙", "乙")["deletions"] == 1
    assert score_transcript("甲乙", "甲丙")["substitutions"] == 1

    @cache
    def distance(a, b):
        if not a or not b:
            return len(a) + len(b)
        if a[0] == b[0]:
            return distance(a[1:], b[1:])
        return 1 + min(distance(a[1:], b), distance(a, b[1:]), distance(a[1:], b[1:]))

    words = ["".join(w) for n in range(1, 5) for w in product("甲乙", repeat=n)]
    for ref, hyp in product(words, repeat=2):
        result = score_transcript(ref, hyp)
        errors = result["substitutions"] + result["deletions"] + result["insertions"]
        assert errors == result["char_errors"] == distance(ref, hyp)
        assert result["cer"] == errors / len(ref)
        assert len(ref) + result["insertions"] == len(hyp) + result["deletions"]
