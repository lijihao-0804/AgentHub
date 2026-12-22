"""Opt-in synthetic lesson checks. Only emit fixed case names, counts and error codes."""

import json
import os
import sys
from itertools import groupby
from uuid import uuid4

from packages.core.canonical.json_hash import canonical_json_hash
from scripts.coach_lesson_grade import cases, grade
from scripts.coach_probe import (
    _ROOT,
    _client,
    _decode,
    _id,
    _match_stream,
    _receipt,
    _require,
    _validate_run,
)


def _emit(report):
    print(json.dumps(report, sort_keys=True), flush=True)


def _run(client, version, samples, report):
    identities = {version}
    for _, group in groupby(samples, key=lambda sample: sample["session"]):
        subject, conversation = str(uuid4()), str(uuid4())
        path = _ROOT + conversation

        def request(stage, method, suffix="", *, status=200, path=path, subject=subject, **kwargs):
            report["stage"] = stage
            reply = client.request(
                method, path + suffix, headers={"X-Coach-Subject": subject}, **kwargs
            )
            _require(reply.status_code == status)
            return reply

        report["revocation_pending"] = True
        try:
            opened = request("bind", "PUT")
            binding = _decode(opened.content)
            _require(binding["conversation_id"] == conversation)
            thread = _id(binding["thread_id"])
            for key in (subject, conversation, thread):
                _require(key not in identities)
                identities.add(key)
            for sample in group:
                case = sample["id"]
                payload = dict(sample["body"], client_token=uuid4().hex)
                report["attempted"] += 1
                run, turn, evidence = _receipt(
                    request("stream", "POST", "/turns/stream", json=payload),
                    api="x-request-id" in opened.headers,
                )
                _require(identities.isdisjoint((run, turn)))
                identities.update((run, turn))
                resolved = _decode(
                    request(
                        "resolve",
                        "POST",
                        "/turns/resolve",
                        json={"client_token": payload["client_token"]},
                    ).content
                )
                _require(resolved == dict(thread_id=thread, run_id=run, turn_id=turn))
                result = _decode(request("receipt", "GET", "/runs/" + run).content)
                _validate_run(result, run, thread)
                _require(result["agent_version_id"] == version)
                _match_stream(evidence, result)
                for field in ("total_input_tokens", "total_output_tokens"):
                    report[field] += result[field]
                errors = grade(
                    case,
                    result["final_output"],
                    result.get("teaching_view"),
                    result.get("code_annotation"),
                )
                report["stage"] = "graded"
                report["errors"][case] = errors
                report["completed"] += 1
                report["cleared"] += int(not errors)
                report["missing"].remove(case)
                _emit(report)
        finally:
            previous = report["stage"]
            request("revoke", "DELETE", status=204)
            report["revocation_pending"] = False
            report["stage"] = previous
    report["stage"] = "finished"


def main():
    samples = cases()
    if sys.argv[1:] != ["--execute"]:
        _emit({"executed": False, "requires": "--execute", "cases": len(samples)})
        return 2 if sys.argv[1:] else 0

    report = {
        "split": "dev",
        "grader_version": "coach-lesson-v3",
        "cases_hash": canonical_json_hash(samples),
        "planned": len(samples),
        "attempted": 0,
        "completed": 0,
        "cleared": 0,
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "errors": {},
        "missing": [sample["id"] for sample in samples],
        "stage": "configuration",
        "revocation_pending": False,
        "passed": False,
    }
    try:
        _require(len(samples) == len(set(report["missing"])) == 9)
        version = _id(os.environ["AGENTHUB_COACH_VERSION_ID"])
        with _client(os.environ["AGENTHUB_COACH_TOKEN"]) as client:
            _run(client, version, samples, report)
        report["passed"] = report["cleared"] == len(samples) and not report["missing"]
    except (Exception, KeyboardInterrupt):
        # Preserve previously verified turns. No retries, provider details or credentials.
        report["passed"] = False
    report["terminal"] = True
    _emit(report)
    return int(not report["passed"])


if __name__ == "__main__":
    sys.exit(main())
