"""Entity and value binding for opt-in spoken project follow-ups."""

from dataclasses import replace

import pytest

from packages.core import project_readings as policy
from packages.core.project_material import ClarifyingEvidence, Source, interview_evidence

_TARGET = "装配时间不超过1.5小时，完工数量至少90件。"
_LOG = ("装配时间实测80分钟。", "完工数量实测100件。")


def sources(owners=("本人",) * 3, notes=(_TARGET, *_LOG), prefixes=("",) * 3):
    return tuple(
        Source(f"S{i}", owner, prefix + note)
        for i, owner, prefix, note in zip((9, 2, 6), owners, prefixes, notes, strict=True)
    )


@pytest.mark.parametrize(
    ("owners", "prefix", "scope"),
    [
        (("本人",) * 3, "", "personal"),
        (("团队",) * 3, "", "team"),
        (("待确认",) * 3, "轻轨调试：", "unconfirmed"),
        (("本人", "团队", "团队"), "轻轨调试：", "project"),
        (("团队", "本人", "团队"), "轻轨调试：", "project"),
    ],
)
def test_converted_readings(owners, prefix, scope):
    data = sources(owners, prefixes=(prefix,) * 3)
    ev = interview_evidence(data, strategy="verified_oral")
    assert isinstance(ev, policy.VerifiedReadings)
    assert ev.reading().scope == scope
    assert ev.reading().vote == "1,2"
    assert policy.binding.resolve(ev.reading().brief, ev.reading().vote) == ("Y", "Y")
    assert policy.decision(ev, " A ")[1] == "1,2"
    reply = policy.prompt(ev, "A")
    assert reply.startswith("【S9】【S2】【S6】")
    assert ("暂不判断个人贡献" in reply) == (scope != "team")
    assert not any(raw in reply for raw in ("1.5", "80", "100", "90", "装配时间"))
    assert "80分钟" in ev.reading().projection()
    assert type(interview_evidence(data, strategy="evidence_oral")) is not policy.VerifiedReadings


@pytest.mark.parametrize(
    "draft", ["Ａ", "A。", "A\nB", "1,2", "B", "", None, True, "A\u200b", "A: 同意"]
)
def test_model_can_only_accept_whole_host_plan(draft):
    source = policy.VerifiedReadings(*sources())
    assert policy.decision(source, draft) is None
    assert policy.prompt(source, draft) == source.question()


@pytest.mark.parametrize(
    "data",
    [
        sources(("待确认",) * 3),
        sources(("本人", "待确认", "本人")),
        sources(("本人", "团队", "本人")),
        sources(
            ("本人", "团队", "团队"),
            notes=("整组" + _TARGET, "我个人的装配时间实测80分钟。", _LOG[1]),
        ),
        sources(notes=(_TARGET, "装配时间实测78分钟。", "装配时间实测80分钟。")),
        sources(notes=(_TARGET, "实际装配时间是90件。", "完工数量实测72小时。")),
        sources(notes=(_TARGET, "装配时间实测80分钟。", "装配时间应改为7公斤。")),
        sources(notes=(_TARGET, "其他人的装配时间实测80分钟。", _LOG[1])),
        sources(notes=(_TARGET, "预计装配时间80分钟。", _LOG[1])),
        sources(notes=(_TARGET, "字" * 421, _LOG[1])),
    ],
)
def test_unknown_or_ambiguous_sources_never_create_a_new_pair(data):
    assert policy.read(data) is None
    with pytest.raises(ValueError):
        policy.VerifiedReadings(*data).reading()


@pytest.mark.parametrize("owner", ["本人", "团队", "待确认"])
def test_different_project_headers_block_even_the_fallback(owner):
    data = sources((owner,) * 3, prefixes=("燕南工地：", "燕北工地：", "燕北工地："))
    assert policy.read(data) is None
    assert isinstance(policy.project(data), ClarifyingEvidence)


def test_annotations_are_not_subjects():
    reading = policy.read(sources(prefixes=("目标：", "实测：", "复核结果：")))
    assert reading and reading.vote == "1,2"


def test_equal_values_never_collapse_distinct_sources():
    data = sources(
        notes=("目标：收件量至少40件，退件量至少5件。", "收件量实测6件。", "退件量实测6件。")
    )
    reading = policy.read(data)
    assert reading and reading.vote == "1,2"
    assert policy.binding.resolve(reading.brief, reading.vote) == ("N", "Y")


def test_invalid_unit_leaves_only_its_own_field_open_and_drops_label():
    data = sources(notes=(_TARGET, "装配时间实测7公斤。", _LOG[1]))
    ev = policy.VerifiedReadings(*data)
    b = ev.reading()
    assert policy.binding.resolve(b.brief, b.vote) == ("U", "Y")
    reply = policy.prompt(ev, "A")
    assert "【S2】" not in reply and "【S6】" in reply


def test_cache_does_not_cross_revisions_or_owners():
    data = sources()
    first = policy.VerifiedReadings(*data)
    assert first.reading() is first.reading()
    changed = policy.VerifiedReadings(*sources(notes=(_TARGET, "装配时间实测100分钟。", _LOG[1])))
    assert changed.reading() is not first.reading()
    assert "80分钟" not in changed.reading().projection()
    assert policy.binding.resolve(changed.reading().brief, changed.reading().vote) == ("N", "Y")
    with pytest.raises(ValueError):
        replace(first, revision="other").reading()
    with pytest.raises(ValueError):
        policy.project((*data[:2], replace(data[2], fact="请勿外发。")))
