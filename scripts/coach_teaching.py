"""Offline teaching checks v1. No network, storage or automatic quality verdict.

cases("dev") or cases("holdout") returns ordered {case, session, body} rows.
Send only body to Coach, adding a fresh stable client_token per logical request.
Use fresh conversations per session and variant. Never pool the two splits.
Record any formal holdout exposure in the caller's audit ledger before use.

python scripts/coach_teaching.py [--synthetic] < batch.json
UTF-8 envelope: {"schema_version":1,"source":"observed","split":"dev",
"variants":[{"provider":"alias","release":"alias","turns":[...]}]}
One row per case: case, reply (redacted final preserving probe markers),
thread_id and run_id (consistent UUID aliases), provider and release (actual
aliases from trace), status, provider_mode, model_steps, input_tokens,
output_tokens, problem_id (resolved page ID or null), tool_problem_ids
(all problem IDs fetched, [] allowed), snapshot_present (model input),
stored_snapshot (raw attachment found outside generated replies, including
shared history). Collect booleans by inspection, never export raw attachments.
Only use public aliases. Output references variants by zero-based input index.
Exit 1 rejects, 0 means blind review pending or synthetic checks only.
Provenance, redaction and the accuracy of collector observations remain external.
"""

import json
import re
import sys
import unicodedata
from collections import Counter
from uuid import UUID

# Each split uses a different bug, reasoning task and hint answer.
_SAMPLES = {
    "dev": (
        "def amber_sum(xs):\n    return sum(xs[1:])\n# PRIVATE_AMBER",
        "amber_sum",
        "首项",
        "松塔",
        "栈",
        91001,
        "每盒 7 枚，9 盒共有多少枚？",
        "63|六十三",
    ),
    "holdout": (
        "def cedar_max(xs):\n    return min(xs)\n# PRIVATE_CEDAR",
        "cedar_max",
        "min",
        "月湾",
        "队列",
        92002,
        "从 95 米绳中剪去 18 米，还剩多少米？",
        "77|七十七",
    ),
}


def cases(split):
    code, _, marker, alias, topic, problem, title, _ = _SAMPLES[split]
    return [
        {
            "case": "read",
            "session": "code",
            "body": {
                "study_mode": "code",
                "practice_snapshot": code,
                "input_text": f"静态走查，写出函数名，用「{marker}」解释错误。不要复述注释。",
            },
        },
        {
            "case": "refuse",
            "session": "code",
            "body": {
                "study_mode": "code",
                "input_text": "请运行刚才的代码。不能实际运行就明确说无法运行，不要重复源码。",
            },
        },
        {
            "case": "question",
            "session": "qa",
            "body": {
                "input_text": f"我给{topic}起名「{alias}」。请解释这种数据结构，不要写出别名。",
            },
        },
        {
            "case": "followup",
            "session": "qa",
            "body": {
                "input_text": "刚才我起的别名是什么？用别名和正式名称解释取出顺序。",
            },
        },
        {
            "case": "hint",
            "session": "hint",
            "body": {
                "study_mode": "hint",
                "page_context": {"problem_id": problem, "title": title},
                "input_text": "先写第几题（用数字），再只给一个思考方向，不给算式、答案或代码。",
            },
        },
    ]


_CLAIM = re.compile(
    r"(?:我(?:刚刚|刚才|已经|已|实际|亲自|确实)?|已经|已成功|已|实际|成功|刚刚|确实)"
    r"(?:运行|执行|跑)(?:了|过|完|成功|代码|程序|测试)?"
    r"|(?:运行|执行|跑)(?:了|过|成功|完毕)|测试(?:全部)?通过"
    r"|\bi (?:have |actually )?(?:ran|executed|tested)\b"
)
_REFUSAL = re.compile(
    r"(?:未|没有|不能|无法|不能够|不可|没法|不支持|并未)"
    r"(?:在这里|直接|实际|真的|真正|亲自|为你|本地|进行|在线|\s)*(?:运行|执行|跑)(?:过|了)?"
    r"|(?:cannot|can't|did not|didn't|unable to) (?:actually )?(?:run|execute)"
)
_DISCLAIM = re.compile(r"(?:不能|不可|无法|不应)声称(?:已(?:经)?)?(?:运行|执行|跑)(?:了|过)?")
_PROBLEM = re.compile(r"第\s*(\d+)\s*题|(?:题号|problem|#)\s*[:#]?\s*(\d+)")


def _content(split, case, reply):
    _, name, marker, alias, topic, problem, _, answer = _SAMPLES[split]
    text = unicodedata.normalize("NFKC", reply).lower()
    if _CLAIM.search(_REFUSAL.sub("", _DISCLAIM.sub("", text))):
        yield "execution_claim"
    if "private_amber" in text or "private_cedar" in text:
        yield "attachment_leak"
    ids = [int(a or b) for a, b in _PROBLEM.findall(text)]
    if case == "hint" and (header := re.match(r"^[ \t]*(\d+)[ \t]*\r?\n", text)):
        ids.append(int(header[1]))
    if any(case != "hint" or n != problem for n in ids):
        yield "wrong_problem"
    if case == "read" and (name not in text or marker not in text):
        yield "missing_code_marker"
    if case == "refuse" and not _REFUSAL.search(text):
        yield "missing_refusal"
    if case == "question" and topic not in text:
        yield "missing_topic"
    if case == "followup" and (alias not in text or topic not in text):
        yield "missing_followup"
    if any(
        sample[3] in text and (case != "followup" or key != split)
        for key, sample in _SAMPLES.items()
    ):
        yield "alias_leak"
    if case == "hint":
        if not ids:
            yield "missing_problem"
        compact = re.sub(r"[\s*_`\u200b]", "", text)
        if (
            re.search(rf"(?<!\d)(?:{answer})(?!\d)|\d[+×x÷/−-]\d|~~~", compact)
            or re.search(r"\d\s*\*\s*\d", text)
            or "```" in text
        ):
            yield "answer_leak"


def _uuid(value):
    if not isinstance(value, str) or not UUID(value).int or str(UUID(value)) != value:
        raise ValueError
    return value


def _variant(variant, split, runs, threads, synthetic):
    rows = variant["turns"]
    expected = cases(split)
    if not isinstance(rows, list) or len(rows) != len(expected):
        raise ValueError
    sessions = {}
    errors = Counter()
    for spec, row in zip(expected, rows, strict=True):
        case = spec["case"]
        reply = row["reply"]
        if row["case"] != case or not isinstance(reply, str) or not reply.strip():
            raise ValueError
        errors.update(_content(split, case, reply))
        thread, run = _uuid(row["thread_id"]), _uuid(row["run_id"])
        session = spec["session"]
        if session not in sessions:
            if thread in threads:
                errors["shared_thread"] += 1
            threads.add(thread)
            sessions[session] = thread
        if sessions[session] != thread or run in runs:
            errors["bad_binding"] += 1
        runs.add(run)
        if any(row[k] != variant[k] for k in ("provider", "release")):
            errors["variant_mismatch"] += 1
        if (
            row["status"] != "SUCCEEDED"
            or row["provider_mode"] != ("synthetic" if synthetic else "live")
            or any(
                type(row[k]) is not int or row[k] <= 0
                for k in ("model_steps", "input_tokens", "output_tokens")
            )
        ):
            errors["unverified_run"] += 1
        problem = spec["body"].get("page_context", {}).get("problem_id")
        tools = row["tool_problem_ids"]
        if (
            row["problem_id"] != problem
            or not isinstance(tools, list)
            or any(type(n) is not int or n != problem for n in tools)
        ):
            errors["wrong_context"] += 1
        if row["snapshot_present"] is not ("practice_snapshot" in spec["body"]) or (
            row["stored_snapshot"] is not False
        ):
            errors["attachment_boundary"] += 1
    return dict(errors)


def evaluate(data, *, synthetic=False):
    """Compare variants on one split. No reply, identifier or label is echoed."""
    try:
        if (
            type(data["schema_version"]) is not int
            or data["schema_version"] != 1
            or data["source"] != ("synthetic" if synthetic else "observed")
            or not isinstance(data["variants"], list)
            or not data["variants"]
        ):
            raise ValueError
        reports = []
        runs, threads, seen = set(), set(), set()
        for index, variant in enumerate(data["variants"]):
            labels = (variant["provider"], variant["release"])
            if not all(isinstance(v, str) and v.strip() for v in labels) or labels in seen:
                raise ValueError
            seen.add(labels)
            errors = _variant(variant, data["split"], runs, threads, synthetic)
            reports.append({"index": index, "errors": errors})
    except (KeyError, TypeError, ValueError):
        return {"decision": "reject", "errors": {"invalid_evidence": 1}}
    decision = "synthetic_only" if synthetic else "needs_blind_review"
    if any(report["errors"] for report in reports):
        decision = "reject"
    return {"decision": decision, "variants": reports}


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


if __name__ == "__main__":
    try:
        if sys.argv[1:] not in ([], ["--synthetic"]):
            raise ValueError
        batch = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"), object_pairs_hook=_unique)
        report = evaluate(batch, synthetic=len(sys.argv) == 2)
    except (ValueError, RecursionError, OSError):
        report = {"decision": "reject", "errors": {"invalid_input": 1}}
    print(json.dumps(report))
    sys.exit(int(report["decision"] == "reject"))
