"""Synthetic lexical contrasts for visible speech, routing and review hints."""

import pytest

from packages.voice.ambiguity import assess
from packages.voice.brief import check_speech_fields
from packages.voice.contracts import VoiceError
from packages.voice.lexicon import correct_terms
from packages.voice.policy import normalize


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("There are no S Q L queries", "There are no SQL queries"),
        ("NO s q l writes", "NO SQL writes"),
        ("N O S Q L 和 S Q L", "NoSQL 和 SQL"),
        ("2.5 G RPC 流量", "2.5 G RPC 流量"),
        ("每秒 10 G R P C 数据", "每秒 10 G RPC 数据"),
        ("比较 g RPC 和 g R P C", "比较 gRPC 和 gRPC"),
        ("每秒 10 Q P S，延迟 -0.25 ms", "每秒 10 QPS，延迟 -0.25 ms"),
        ("线程持的锁与线程持的拒绝策略", "线程持的锁与线程池的拒绝策略"),
        ("这些资源是哪个线程持的？", "这些资源是哪个线程持的？"),
    ],
)
def test_transcript_and_request_keep_the_same_claim(raw, expected):
    assert correct_terms(raw) == expected
    assert normalize(raw) == expected.translate(str.maketrans("，？", ",?"))
    assert correct_terms(expected) == expected


def test_width_folding_keeps_the_unit_separate_in_both_paths():
    raw = "１２．５　Ｇ　Ｒ Ｐ Ｃ"
    visible = correct_terms(raw)
    assert visible == "１２．５　Ｇ　RPC"
    assert correct_terms(visible) == visible
    assert normalize(raw) == normalize(visible) == "12.5 G RPC"


@pytest.mark.parametrize("predicate", ["不可能是", "不会等于", "未必为", "不应该有", "不能返回"])
def test_negative_predicate_is_not_a_question_word(predicate):
    assert not assess(f"请问为什么结果{predicate}七？").risk
    assert assess(f"先写入再删除，结果{predicate}7？").reason == "ordered_steps"
    assert assess("请问为什么不重试，最后结果是七？").reason == "question_number"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("先 push x 再 pop y，最后返回什么？", "ordered_steps"),
        ("先 PUT key 再 GET key，结果呢？", "ordered_steps"),
        ("先看 get2 再看 put3，结果呢？", "none"),
        ("先看 input_get 再看 getter，结果呢？", "none"),
        ("先 PUSH 9，然后 pop，返回七。", "question_number"),
    ],
)
def test_operation_tokens_do_not_merge_with_arguments(text, expected):
    assert assess(text).reason == expected


@pytest.mark.parametrize("field", ["password: sample", "密钥是Fake123", "API_KEY=sample"])
def test_credential_rejection_survives_correction(field):
    raw = "no S Q L，线程持的锁，" + field
    for text in (raw, correct_terms(raw)):
        with pytest.raises(VoiceError) as denied:
            check_speech_fields(text)
        assert denied.value.code == "private_speech"
    with pytest.raises(VoiceError, match="private_speech"):
        normalize(raw)


@pytest.mark.parametrize("pair", ["「」", "『』", "“”", "‘’", '""', "''", "＂＂", "＇＇", "``"])
def test_quoted_values_are_not_asr_prose(pair):
    literal = pair[0] + " Ａ  ２　Ｓ Ｑ Ｌ\t哈西表，线程持的拒绝策略 " + pair[1]
    raw = "  Ｓ Ｑ Ｌ   比较" + literal + " 和  Ｔ Ｃ Ｐ  "
    assert correct_terms(raw) == "  SQL   比较" + literal + " 和  TCP  "
    expected = "SQL 比较" + literal + " 和 TCP"
    assert normalize(raw) == normalize(expected) == expected


@pytest.mark.parametrize(
    "text",
    [
        "SQL比较「Ａ  ２」和「A 2」",
        "比较『“Ａ  ２”』和‘A 2’",
        "SQL 比较 'O''Ｒ  哈西表' 和 ''",
        "SQL 比较 N'Ａ  ２' 和 N'A  2'",
        r'判断 "a\" Ｂ  Ｃ" 是否相等',
        "don't fold 'Ａ  ２' or 'A 2'",
        "比较「  」和「 」",
    ],
)
def test_literal_boundaries(text):
    assert normalize(text) == correct_terms(text) == text


@pytest.mark.parametrize(
    "raw",
    [
        "比较「password: sample」",
        "解释 ‘Ａ Ｐ Ｉ  key＝synthetic123456’",
        "解释 “token”：sample",
        "SQL 比较 'A P I key=sample' 和 'abc'",
    ],
)
def test_literal_protection_never_exempts_private_fields(raw):
    with pytest.raises(VoiceError) as denied:
        normalize(raw)
    assert denied.value.code == "private_speech"
