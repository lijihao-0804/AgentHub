"""Offline public-card matching, with synthetic utterances and CSV data."""

import csv

import pytest

from packages.voice.interview_cards import lookup_interview

RETRY = "interview.retry_after"
CSV = "interview.python_csv"


@pytest.mark.parametrize(
    "query",
    [
        "Retry-After 的秒数从什么时候开始算？",
        "ＨＴＴＰ 的 Retry After 怎么用？",
        "503 响应头里 retry-after 是过去的日期",
        "四二九响应的 Retry After 可以是小数秒吗",
        "HTTP 响应头给了重试日期，需要等待多久",
    ],
)
def test_retry_after(query):
    card = lookup_interview(query)[0]
    assert card["id"] == RETRY
    assert card["source"] == "https://www.rfc-editor.org/rfc/rfc9110.html#section-10.2.3"
    for fact in ("两种格式", "非负十进制整数", "收到响应", "零秒", "HTTP 日期", "已过", "为零"):
        assert fact in card["fact"]


@pytest.mark.parametrize(
    "query",
    [
        "Python 读取 CSV 怎么保留引号里的换行？",
        "Ｃ Ｓ Ｖ 点 reader 的 newline 参数",
        "csv.reader 和 open 怎么配合",
        "Python 的 C S V 有跨行字段",
        "用 open 读取 csv 文件，newline 传什么？",
    ],
)
def test_python_csv(query):
    card = lookup_interview(query)[0]
    assert card["id"] == CSV
    assert card["source"] == "https://docs.python.org/3/library/csv.html#csv.reader"
    for fact in ("csv.reader", "open", "newline", "空字符串", "保留原始换行", "引号", "记录"):
        assert fact in card["fact"]


@pytest.mark.parametrize(
    "query",
    [
        "请求超时重试应该等几秒？",
        "HTTP 日期格式是怎样的？",
        "响应头 Expires 过期怎么办",
        "HTTP XRetry-Afterward 格式",
        "Kafka 的 retry_after 字段存秒还是毫秒",
        "https://example.org/Retry-After 日期",
        "Python 读普通文本换行如何处理",
        "Python csv 怎样识别分隔符",
        "Python 的 csv.writer 写入文件为什么多了换行",
        "Python 写出 CSV 时 open 的 newline 怎么配置",
        "CSV 引号里能换行吗",
        "Java 的 CSVReader 如何读取多行",
        "Go 语言 csv.Reader 怎么处理换行",
        "Python pandas.read_csv 读取多行字段",
        "MyCSVReader 怎么处理 newline",
        "https://example.org/csv.reader 换行",
    ],
)
def test_unrelated_domains_do_not_receive_protocol_cards(query):
    assert {row["id"] for row in lookup_interview(query)}.isdisjoint({RETRY, CSV})


def test_csv_embedded_line_endings_are_data(tmp_path):
    path = tmp_path / "sample.csv"
    path.write_bytes(b'1,"a\r\nb\rc\nd"\r\n2,end\r\n')
    with path.open(encoding="ascii", newline="") as source:
        assert list(csv.reader(source)) == [["1", "a\r\nb\rc\nd"], ["2", "end"]]
    with path.open(encoding="ascii") as source:
        assert next(csv.reader(source)) == ["1", "a\nb\nc\nd"]
