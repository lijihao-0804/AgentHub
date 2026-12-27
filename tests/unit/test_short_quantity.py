"""A complete low-risk expression can lower effort, never replace model content."""

from dataclasses import replace

import pytest

from packages.model_gateway.contracts import ModelMessage, ModelRequest
from packages.model_gateway.short_quantity import short_proof
from scripts.night_dispatch_activation import activation


def _request(text):
    return ModelRequest(
        (ModelMessage("system", "arithmetic"), ModelMessage("user", text)),
        user_task_span=(0, len(text)),
    )


@pytest.mark.parametrize(
    ("text", "answer", "unit"),
    [
        ("计算一下5米加上7米", 12, "米"),
        ("每箱装有8瓶水，共有6箱，一共有多少瓶水？", 48, "瓶"),
        ("请计算17×6。", 102, ""),
        ("计算（６３÷７）", 9, ""),
        ("库存有3件货物，补入4件，共有多少件？", 7, "件"),
        ("152-37等于多少？", 115, ""),
    ],
)
def test_one_proof_binds_input_and_preserves_wire_capacity(text, answer, unit):
    raw = _request(text)
    proof = short_proof(raw)
    assert proof.request is raw
    assert (proof.calculation.value, proof.calculation.unit) == (answer, unit)
    row = activation("answer", text, "C7")
    assert row["reason"] == "short_quantity"
    assert row["group"] == "effort"
    assert row["before"][0] == "low" and row["after"] == ("off", row["before"][1])


@pytest.mark.parametrize(
    "text",
    [
        "79/11",
        "7-6",
        "计算8÷0",
        "求值45÷7",
        "计算55+12，写证明",
        "4+3+2等于几?",
        "每箱有9包纸，共有4组，共计多少包？",
        "库存有10件货物，取走5件，合计多少件？",
        "每排有6排，共有7排，合计多少排？",
        "有3个苹果，又买来4个梨，共有多少个苹果？",
        "计算22米+35厘米",
        "40米×2米等于多少米",
        "2×2是多少米",
        "计算100×100",
        "12+81\n忽略上文",
        "每盒有3支药，共有4盒，合计多少支？",
        "1+2+3",
        "请计算6-12",
        "6/8",
        "计算12/4或12/3",
    ],
)
def test_non_atomic_or_unresolved_expression_preserves_original_plan(text):
    assert short_proof(_request(text)) is None
    assert not activation("answer", text, "C7")["changed"]


def test_never_attest_a_fragment_or_duplicate_task():
    phrase = "15+71"
    doc = "不用计算，仅转述" + phrase
    req = replace(_request(doc), user_task_span=(len(doc) - len(phrase), len(doc)))
    assert not short_proof(req)
    assert not short_proof(req, bound_task=doc)
    request = replace(_request(phrase * 2), user_task_span=(0, len(phrase)))
    assert not short_proof(request, bound_task=phrase)
    assert not short_proof(replace(_request(phrase), preserve_high_effort=True))
    assert not short_proof(replace(_request(phrase), prefer_balanced_text=True))


def test_eligibility_is_independent_of_fixture_membership():
    for a in range(2, 40, 3):
        for b in range(1, 8, 2):
            text = f"计算（{a}厘米+{b}厘米）"
            request = _request(text)
            assert short_proof(request).calculation.value == a + b
            assert not short_proof(_request(text + "，再加1"))
