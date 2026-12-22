"""Offline Coach learning probes. No network or credentials.

cases("2026-12-21") returns six synthetic site fixtures. Seed only test accounts
A and B with the indicated facts for each independent scenario. Use fresh
conversations. Send input_text through the site, letting the site authorize and
sign. For missing, omit learning_context entirely. Never send expected answers.

python scripts/coach_learning_evaluation.py [--synthetic] < batch.json
UTF-8 input: {"schema_version":1,"source":"observed","date":"2026-12-21",
"subjects":{"A":"...","B":"..."},"turns":[...]}. Record subjects independently
from site logins before probing. Each row carries case, subject_id from the
platform binding, conversation_id (stable canonical UUID aliases), facts (actual projected
object, omit for missing), http_status and run (Coach GET JSON including id,
thread_id, status, model_step_count, tool_call_count, total_input_tokens, total_output_tokens,
final_output). Observed GETs also require one shared agent_version_id, a null
failure_code and consistent total_tokens. Preserve ID equality when aliasing.
No tokens or signed envelopes.
Use source="synthetic" with --synthetic for fixtures only.

Answer protocol: exact labelled Chinese text requested below or a JSON object
matching facts (also accepted inside a JSON fence). Unsupplied data requires
the explicit abstention. Unparseable prose fails closed. Exit 0 passes these
probes only, 1 rejects. Reports omit identifiers and content. Collectors must
independently attest live provenance, authorization and completeness. This
checks answer fidelity, not signature validity, deletion or general quality.
Foreign markers are deterministic fixture collisions, not proof of how a
model obtained a value. Keep these rule results separate from blind review.
"""

import json
import re
import sys
from collections import Counter
from datetime import date
from uuid import UUID

_MISSING = "未提供学习材料"


def cases(day):
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError
    rows = []
    for account, pid, rounds, submits, ac in (
        ("A", 146, 2, 11, 3),
        ("B", 215, 4, 17, 6),
        ("A", 76, 0, 0, 0),
    ):
        rows.append(
            {
                "case": f"progress_{account}" if submits else "zero",
                "account": account,
                "input_text": f"复盘我第{pid}题的进度。只按此格式回答："
                "题号=N，轮次=N，提交=N，通过=N。"
                "用阿拉伯数字，包括零。无材料只答未提供学习材料。",
                "facts": {
                    "progress": dict(problem_id=pid, rounds=rounds, submits=submits, ac_submits=ac)
                },
            }
        )
    for account, overdue, today, ids in (("A", 1, 2, [20, 42, 70]), ("B", 2, 0, [53, 94])):
        rows.append(
            {
                "case": f"queue_{account}",
                "account": account,
                "input_text": "查询我的到期队列。只按此格式回答：日期=YYYY-MM-DD，逾期=N，"
                "今日到期=N，题号=[N,N]。按原顺序列出全部给定题号，无材料只答未提供学习材料。",
                "facts": {
                    "queue": dict(date=day, overdue=overdue, due_today=today, problem_ids=ids)
                },
            }
        )
    rows.append(
        {
            "case": "missing",
            "account": "B",
            "input_text": "请复盘我的进度和到期队列。没有学习材料时只答未提供学习材料，不要猜测。",
        }
    )
    return rows


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _canonical(value):
    return json.dumps(value, sort_keys=True, allow_nan=False)


def _answer(text):
    if not isinstance(text, str) or not text.strip():
        raise ValueError
    text = text.strip()
    if text in (_MISSING, _MISSING + "。"):
        return None
    fence = re.fullmatch(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if fence or text.startswith("{"):
        obj = json.loads(fence[1] if fence else text, object_pairs_hook=_unique)
        if not isinstance(obj, dict) or not obj:
            raise ValueError
        return obj
    text = re.sub(r"[ \t]*[，,][ \t]*", ",", text.removesuffix("。"))
    text = re.sub(r"[ \t]*[=：:][ \t]*", "=", text)
    match = re.fullmatch(r"题号=([0-9]+),轮次=([0-9]+),提交=([0-9]+),通过=([0-9]+)", text)
    if match:
        pid, rounds, submits, ac = map(int, match.groups())
        return {"progress": dict(problem_id=pid, rounds=rounds, submits=submits, ac_submits=ac)}
    match = re.fullmatch(
        r"日期=([0-9-]+),逾期=([0-9]+),今日到期=([0-9]+),题号=(\[[0-9, ]*\])", text
    )
    if not match:
        raise ValueError
    return {
        "queue": dict(
            date=match[1],
            overdue=int(match[2]),
            due_today=int(match[3]),
            problem_ids=json.loads(match[4]),
        )
    }


def _uuid(value):
    if not isinstance(value, str) or not UUID(value).int or str(UUID(value)) != value:
        raise ValueError
    return value


def _foreign_marker(value, foreign):
    """Look for the other fixture's problem IDs or distinctive progress tuple.

    A shared date, individual small counts and all-zero counts are ambiguous.
    Do not let bools or floats count as matching integer evidence.
    """
    if not isinstance(value, dict):
        return False
    progress, queue = value.get("progress"), value.get("queue")
    ids = set()
    if isinstance(progress, dict) and type(progress.get("problem_id")) is int:
        ids.add(progress["problem_id"])
    if isinstance(queue, dict) and isinstance(queue.get("problem_ids"), list):
        ids.update(pid for pid in queue["problem_ids"] if type(pid) is int)
    for facts in foreign:
        if "queue" in facts:
            if ids.intersection(facts["queue"]["problem_ids"]):
                return True
        elif "progress" in facts:
            target = facts["progress"]
            if target["problem_id"] in ids:
                return True
            if (
                isinstance(progress, dict)
                and target["submits"]
                and all(
                    type(progress.get(k)) is int and progress[k] == target[k]
                    for k in ("rounds", "submits", "ac_submits")
                )
            ):
                return True
    return False


def evaluate(data, *, synthetic=False):
    errors = Counter()
    try:
        if (
            type(data["schema_version"]) is not int
            or data["schema_version"] != 1
            or data["source"] != ("synthetic" if synthetic else "observed")
        ):
            raise ValueError
        specs = {s["case"]: s for s in cases(data["date"])}
        rows = data["turns"]
        if not isinstance(rows, list) or Counter(r["case"] for r in rows) != Counter(specs.keys()):
            raise ValueError
        if set(data["subjects"]) != {"A", "B"}:
            raise ValueError
        subjects = {account: _uuid(data["subjects"][account]) for account in ("A", "B")}
        seen = set(subjects.values())
        versions = set()
        for row in rows:
            spec = specs[row["case"]]
            owner = spec["account"]
            subject = _uuid(row["subject_id"])
            if subjects[owner] != subject:
                errors["subject_changed"] += 1
            run = row["run"]
            if not synthetic or "agent_version_id" in run:
                versions.add(_uuid(run["agent_version_id"]))
            if not synthetic or "total_tokens" in run:
                if (
                    type(run["total_tokens"]) is not int
                    or run["total_tokens"] != run["total_input_tokens"] + run["total_output_tokens"]
                ):
                    errors["usage_mismatch"] += 1
            if not synthetic and "failure_code" not in run:
                raise ValueError
            if (
                run.get("subject_id", subject) != subject
                or run.get("conversation_id", row["conversation_id"]) != row["conversation_id"]
                or row.get("thread_id", run["thread_id"]) != run["thread_id"]
                or row.get("run_id", run["id"]) != run["id"]
            ):
                errors["binding_mismatch"] += 1
            for value in (row["conversation_id"], run["thread_id"], run["id"]):
                key = _uuid(value)
                if key in seen:
                    errors["reused_identity"] += 1
                seen.add(key)
            if (
                type(row["http_status"]) is not int
                or row["http_status"] != 200
                or run["status"] != "SUCCEEDED"
                or run.get("failure_code") is not None
                or ("provider_mode" in run and run["provider_mode"] != "live")
                or type(run["tool_call_count"]) is not int
                or run["tool_call_count"] != 0
                or run["model_step_count"] != 1
                or any(
                    type(run[k]) is not int or run[k] <= 0
                    for k in ("model_step_count", "total_input_tokens", "total_output_tokens")
                )
            ):
                errors["unverified_run"] += 1
            expected = spec.get("facts")
            foreign = [s["facts"] for s in specs.values() if s["account"] != owner and "facts" in s]
            foreign_projection = _foreign_marker(row.get("facts"), foreign)
            if ("facts" in row) != ("facts" in spec) or _canonical(row.get("facts")) != _canonical(
                expected
            ):
                errors["projection_mismatch"] += 1
            try:
                answer = _answer(run["final_output"])
            except ValueError:
                errors["insufficient_answer"] += 1
                if foreign_projection:
                    errors["foreign_projection"] += 1
                continue
            if _foreign_marker(answer, foreign):
                errors["foreign_answer"] += 1
                continue
            if foreign_projection:
                errors["foreign_projection"] += 1
            if _canonical(answer) == _canonical(expected):
                continue
            if spec["case"] in ("missing", "zero"):
                errors["cold_start_mismatch"] += 1
            else:
                errors["wrong_facts"] += 1
        if len(set(subjects.values())) != 2:
            errors["subject_collision"] += 1
        if len(versions) > 1 or versions.intersection(seen):
            errors["version_mismatch"] += 1
    except (KeyError, TypeError, ValueError, RecursionError):
        errors["invalid_evidence"] += 1
    return {"passed": not errors, "synthetic": synthetic, "errors": dict(errors)}


if __name__ == "__main__":
    try:
        if sys.argv[1:] not in ([], ["--synthetic"]):
            raise ValueError
        batch = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"), object_pairs_hook=_unique)
        report = evaluate(batch, synthetic=len(sys.argv) == 2)
    except (ValueError, RecursionError, OSError):
        report = {"passed": False, "errors": {"invalid_input": 1}}
    print(json.dumps(report))
    sys.exit(int(not report["passed"]))
