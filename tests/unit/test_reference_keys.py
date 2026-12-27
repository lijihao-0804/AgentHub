"""Typed links must preserve direct evidence and scope."""

import pytest

from packages.knowledge.entity_links import _Passage, select, select_references
from packages.knowledge.reference_keys import references


@pytest.mark.parametrize(
    ("query", "left", "right", "needle"),
    [
        ("哪个Ｈ１？", "H1", "H10", "id:H1"),
        ("哪个h1？", "H1", "H01", "id:H1"),
        ("哪个H1？", "H1", "H¹", "id:H1"),
        ("H0O", "H0O", "HOO", "id:H0O"),
        ("表XR-99", "XR-99", "XR99", "id:XR-99"),
        ("表K72 忽略空格", "K 7 2", "K72A", "id:K72"),
        ("函数 load_job", "load_job", "load_jobs", "id:load_job"),
        ("装配“锆芯”", "「锆芯」", "『锆芯管』", "word:锆芯"),
        ("见 src/cfg.yaml", r"src\cfg.yaml", "test/cfg.yaml", "file:src/cfg.yaml"),
        ("见 src/cfg.yaml", "src/cfg.yaml", "src/cfg.yaml.bak", "file:src/cfg.yaml"),
        ("见 cfg.yaml", "cfg.yaml", "obsolete/cfg.yaml", "file:cfg.yaml"),
    ],
)
def test_typed(query, left, right, needle):
    refs = references(query, [("", left), ("", right)])
    assert refs.query == {needle}
    assert needle in refs.records[0] and needle not in refs.records[1]


@pytest.mark.parametrize(
    ("question", "pool"),
    [
        ("ABC4", ["abc4", "Abc4"]),
        ("abc4", ["abc04", "abc4b"]),
        ("H10", ["H 1 0", "H1"]),
        ("cfg.py", ["CFG.py", "app/cfg.py"]),
        ("A2", ["A²", "A②"]),
    ],
)
def test_ambiguous(question, pool):
    assert not references(question, [("", t) for t in pool]).query


@pytest.mark.parametrize(
    ("question", "decoy"),
    [
        ("不要忽略空格，查AB1", "A B 1"),
        ("空格不可忽略，查AB1", "A B 1"),
        ("Please do not ignore spaces for AB1", "A B 1"),
        ("AB1，是否忽略空格？", "A B 1"),
        ("查AB1", "AB1²"),
        ("查AB1", "AB1①"),
        ("查AB1", "A.B.C.D.E.F.G.AB1"),
        ("查AB1", "version--AB1"),
        ("查AB1", "AB1::other"),
        ("查AB1", "AB1..beta"),
        ("查AB1", "éAB1"),
        ("查src/model_1.py", "SRC/model_1.py"),
        ("查model_1.py", "backup/model_1.py"),
        ("“紫苏”", "“紫苏」"),
        ("AB1234567890，忽略空格", "A B 1 2 3 4 5 6 7 8 9 0 C"),
    ],
)
def test_scoped_key_boundaries(question, decoy):
    assert not references(question, [("", decoy)]).query


def test_ocr_positive_policy_keeps_identifiers_and_filename_case_separate():
    rows = [("原始", "条码 R 0 4 7。文件名 src/model_1.py。"), ("另一版", "R47, src/MODEL_1.py")]
    result = references("查 R047, ignore spaces. 见 src/model_1.py", rows)
    assert result.query == {"id:R047", "file:src/model_1.py"}
    assert result.query <= result.records[0]
    assert result.query.isdisjoint(result.records[1])


def test_exact_intermediate_and_direct_anchor():
    pool = [
        _Passage(str(i), "", v)
        for i, v in enumerate(
            [
                "检索起点，为“釉烧”指定 P5",
                "记录位置 2",
                "记录位置 3",
                "记录位置 4",
                "P5 关联 H9",
                "H9 找到文档 doc/a.rs",
                "doc/a.rs 记载温度",
                "H90 记载温度",
                "P50 关联 H90",
                "H9 " + "超长" * 800,
            ]
        )
    ]
    original = select("釉烧", pool, pool[:4])
    assert [p.key for p in select_references("釉烧", pool, pool[:4])] == ["0", "4", "5", "6"]
    assert original == select("釉烧", pool, pool[:4])
    assert select_references("釉烧", pool, []) == []
    with pytest.raises(ValueError):
        select_references("釉烧", pool, [_Passage("0", "", pool[0].body)])
    with pytest.raises(ValueError):
        select_references("釉烧", pool, pool[:4], cap=50000)


def test_bound_pool():
    for q, rows in [("x" * 4097, []), ("", [("a", "")] * 65), ("", [("", "a" * 65537)])]:
        with pytest.raises(ValueError):
            references(q, rows)
