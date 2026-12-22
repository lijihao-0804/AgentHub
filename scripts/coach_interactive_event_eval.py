"""Three synthetic loopback turns. Only an explicit evaluate call makes requests.

Supply a zero-retry coach_probe client. Return aggregate receipt evidence only.
This checks selection fidelity and card isolation, not browser consent or rendering.
"""

import re
import unicodedata
from uuid import uuid4

from packages.core.interactive import normalize_view
from scripts.coach_probe import (
    _ROOT,
    _decode,
    _id,
    _match_stream,
    _receipt,
    _require,
    _validate_run,
)

_LABELS = ["青松", "白桦", "红枫"]
_VALUES = [-37, 52, 84]
_SOURCE = "请只画一张柱状图，按顺序展示青松、白桦、红枫的库存变化量，分别为 -37、52、84。"
_QUESTION = (
    "我现在选中的是哪一项？正文只写“名称=数值”，保留正负号，不列其他项。"
    "请再生成一张新的柱状图，只保留这次选中的一项，标签和数值不变。"
)


def _bars(run, labels, values):
    view = normalize_view(run.get("interactive_view"))
    _require(view is not None and len(view["blocks"]) == 1)
    block = view["blocks"][0]
    _require(block["type"] == "bars" and block["labels"] == labels and block["values"] == values)
    _require(not any(name in block["title"] for name in _LABELS if name not in labels))
    return block


def _answer(text, label, value):
    text = unicodedata.normalize("NFKC", text).replace("−", "-")
    text = re.sub(r"\*\*([^*\n]+)\*\*|`([^`\n]+)`", r"\1\2", text).strip()
    sign = r"\+?" if value >= 0 else ""
    return bool(re.fullmatch(rf"{re.escape(label)}\s*[=:]\s*{sign}{value}[。.]?", text))


def evaluate(client, version) -> dict:
    """No replay or fallback. Stop on invalid receipts and always try to revoke."""
    report = dict(
        passed=False,
        attempted=0,
        completed=0,
        revoked=False,
        stage="version",
        input_tokens=0,
        output_tokens=0,
        selections=0,
        source_unchanged=False,
    )
    conversation, subject = str(uuid4()), str(uuid4())
    path = _ROOT + conversation

    def request(method, suffix="", status=200, **kwargs):
        response = client.request(
            method,
            path + suffix,
            follow_redirects=False,
            headers={"X-Coach-Subject": subject, "X-Request-ID": str(uuid4())},
            **kwargs,
        )
        _require(response.status_code == status)
        return response

    def read(run_id):
        result = _decode(request("GET", "/runs/" + run_id).content)
        _validate_run(result, run_id, thread)
        _require(result["agent_version_id"] == version)
        return result

    def turn(question, event=None):
        token = {"client_token": uuid4().hex}
        body = dict(token, presentation="interactive-v1", study_mode="auto", input_text=question)
        if event is not None:
            body["view_event"] = event
        report["stage"] = "stream"
        report["attempted"] += 1
        response = request("POST", "/turns/stream", json=body)
        run, turn_id, evidence = _receipt(response, api=True)
        _require(seen.isdisjoint((run, turn_id)))
        seen.update((run, turn_id))
        report["stage"] = "resolve"
        resolved = _decode(request("POST", "/turns/resolve", json=token).content)
        _require(resolved == dict(thread_id=thread, run_id=run, turn_id=turn_id))
        report["stage"] = "receipt"
        result = read(run)
        _match_stream(evidence, result)
        report["completed"] += 1
        report["input_tokens"] += result["total_input_tokens"]
        report["output_tokens"] += result["total_output_tokens"]
        return result

    try:
        seen = {_id(version), conversation, subject}
        report["stage"] = "open"
        try:
            binding = _decode(request("PUT").content)
            _require(binding["conversation_id"] == conversation)
            thread = _id(binding["thread_id"])
            _require(thread not in seen)
            seen.add(thread)
            source = turn(_SOURCE)
            report["stage"] = "source_card"
            bars = _bars(source, _LABELS, _VALUES)
            for frame in (2, 0):
                label, value = bars["labels"][frame], bars["values"][frame]
                result = turn(_QUESTION, {"run_id": source["id"], "block": 0, "frame": frame})
                report["stage"] = "selected_answer"
                _require(_answer(result["final_output"], label, value))
                report["stage"] = "selected_card"
                _bars(result, [label], [value])
                report["selections"] += 1
            report["stage"] = "source_readback"
            original = read(source["id"])
            _bars(original, _LABELS, _VALUES)
            _require(original["interactive_view"] == source["interactive_view"])
            _require(original["final_output"] == source["final_output"])
            report["source_unchanged"] = True
        finally:
            stage = report["stage"]
            report["stage"] = "revoke"
            request("DELETE", status=204)
            report["revoked"] = True
            report["stage"] = stage
        report.update(passed=True, stage="done")
    except Exception:
        # Never expose response bodies, identity, headers, URLs or transport exceptions.
        return report
    return report
