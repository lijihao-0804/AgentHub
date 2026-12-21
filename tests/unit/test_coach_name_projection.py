import pytest

from apps.api.coach_material import project_hidden_name


@pytest.mark.parametrize(
    "text",
    [
        "我给旅行计划起名「远山」。不要写出别名，请讲讲准备工作。",
        "我把栈称为“书堆”，请勿使用该昵称。",
        '我给C++取名"练习场"。别说出代号。',
    ],
)
def test_explicit_withholding(text):
    projected = project_hidden_name(text)
    assert projected and "正式术语" in projected
    assert not any(x in projected for x in ("远山", "书堆", "练习场"))


@pytest.mark.parametrize(
    "text",
    [
        "我给旅行计划起名「远山」。请使用别名。",
        "我给旅行计划起名「远山」。不要写出别名远山。",
        "我给旅行计划起名「旅行」。别使用别名。",
        "我给旅行计划起名「远山」。写出别名。",
        "打印：我给旅行计划起名「远山」。不要写出别名。",
    ],
)
def test_ambiguous_or_no_withholding(text):
    assert project_hidden_name(text) is None
