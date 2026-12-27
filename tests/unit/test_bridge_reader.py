"""Invented contexts only. No evaluation inputs, answer labels or provider."""

from itertools import permutations

import pytest

from benchmarks.public_rag.bridge_reader import BRIDGE, connected
from benchmarks.public_rag.bridge_trial import Passage
from benchmarks.public_rag.calibrated_reader import CALIBRATED, _response

QUESTION = "Where is the supplier of the Orion project based?"
CONTEXT = (
    Passage("x", "Orion", "The project uses contract AB-17."),
    Passage("z", "Contracts", "Supplier under AB-17 is Juniper."),
    Passage("q", "Juniper", "The supplier is based in Bergen."),
    Passage("y", "Contracts", "Supplier under AB-18 is Juniper."),
)


def test_prompt_preserves_both_calibrated_decisions():
    assert BRIDGE.endswith(CALIBRATED)
    assert '{"missing":"link"}' in BRIDGE
    for raw, reason in [
        ('{"answer":"Bergen","support":["P00"]}', ""),
        ('{"missing":"link"}', "link"),
    ]:
        _, actual = _response(raw, {"P00": "opaque"}, calibrated=True)
        assert actual == reason


def test_answer_literal_cannot_supply_the_missing_contract():
    for indices in permutations((0, 1, 2)):
        assert connected(QUESTION, CONTEXT, indices)
    # Even a visible but uncited contract cannot supply the missing edge.
    assert not connected(QUESTION, CONTEXT, (2, 0))
    assert not connected(QUESTION, CONTEXT, (0, 3, 2))
    assert not connected(QUESTION, CONTEXT, (2,))
    assert not connected(QUESTION, CONTEXT, (1, 2))
    assert not connected(QUESTION, CONTEXT[::2], (0, 1))


def test_every_handoff_matters_even_when_both_ends_have_neighbours():
    docs = [
        Passage("3", "翠湖站", "翠湖站委托云雀。"),
        Passage("1", "云雀", "服务代码为Ｘ－３４。"),
        Passage("2", "分派单", "x-34 分派给松柏。"),
        Passage("0", "松柏", "驻地为鹤城。"),
    ]
    q = "翠湖站委托服务的驻地在哪？"
    assert connected(q, docs, (3, 1, 0, 2))
    assert not connected(q, docs, (3,))
    docs[2] = Passage("2", "分派单", "x-35 分派给松柏。")
    assert not connected(q, docs, (0, 1, 2, 3))


def test_direct_facts_and_comparisons_do_not_require_an_invented_bridge():
    docs = [
        Passage("a", "Juniper", "Established in 2017."),
        Passage("b", "Cedar", "Founded in 2019."),
    ]
    assert connected("When was Juniper established?", docs, (0,))
    assert connected("Which is older, Juniper or Cedar?", docs, (1, 0))
    assert not connected("Which is older, Juniper or Larch?", docs, (0, 1))
    assert connected("谁负责《青松》？", [Passage("c", "青松", "由小李负责。")], (0,))


def test_repeating_the_question_and_year_is_not_an_edge():
    docs = [
        Passage("a", "Report", "Atlas had a 2024 project in Oslo."),
        Passage("b", "Report", "The 2024 project in Lima cost 90."),
    ]
    assert not connected("What did the Atlas project cost in 2024?", docs, (0, 1))


def test_shared_headers_are_not_bridges_and_ids_are_whole_tokens():
    docs = [
        Passage("a", "Winter bulletin", "Maple chose vendor VND-15."),
        Passage("b", "Winter bulletin", "VND-16 supplies ink."),
    ]
    assert not connected("What does the vendor chosen by Maple supply?", docs, (0, 1))
    assert not connected("What does VND-15 supply?", docs, (1,))
    assert connected("What does VND-16 supply?", docs, (1,))
    assert connected("订单ＶＮＤ－１６由谁供应？", [Passage("x", "", "由林杉供应VND-16号。")], (0,))
    assert connected("哪个城市的花是牡丹？", [Passage("c", "牡丹", "洛阳市的市花。")], (0,))


def test_body_only_links_need_neither_headings_nor_source_keys():
    docs = [
        Passage("opaque-a", "", "Cobalt sends orders to Mira."),
        Passage("opaque-b", "", "Mira works in Bath."),
    ]
    assert connected("Where does the recipient of Cobalt orders work?", docs, (1, 0))


@pytest.mark.parametrize("indices", [(), (-1,), (4,), (False,), (0, 0), (1.0,)])
def test_invalid_citations_are_not_a_chain(indices):
    assert not connected(QUESTION, CONTEXT, indices)


def test_visible_reply_gate_distinguishes_invalid_from_abstention():
    from benchmarks.public_rag.bridge_reader import gate_reply

    answer = '{"answer":"Bergen","support":["x","z","q"]}'
    refusal = '{"missing":"value"}'
    assert gate_reply(QUESTION, CONTEXT, answer) == answer
    assert gate_reply(QUESTION, CONTEXT, refusal) == refusal
    assert gate_reply(QUESTION, CONTEXT, answer.replace('"z",', "")) == '{"missing":"link"}'
    with pytest.raises(ValueError):
        gate_reply(QUESTION, CONTEXT, answer.replace('"z"', '"foreign"'))
    with pytest.raises(ValueError):
        gate_reply(QUESTION, CONTEXT + CONTEXT, answer)
