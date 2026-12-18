"""Exercise the five-arm pipeline with local retrieval and mock HTTP."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

import httpx

from benchmarks.experiments.e4_rag_e2e.highhop import paid_runner
from benchmarks.experiments.e4_rag_e2e.p1_07_control import _new_local_engine


async def run(output: Path) -> dict:
    cases = [{"query_id": f"local-{hop}", "hop": hop, "group_id": f"local-{hop}"}
             for hop in (3, 4)]
    records = {
        case["query_id"]: {
            "question": "Which city is named in the fictional records?",
            "answer": "Paris",
            "answer_aliases": [],
            "paragraphs": [
                {
                    "title": f"Fictional record {index}",
                    "paragraph_text": (
                        f"Record {index} names Paris and describes a bridge fact."
                    ),
                    "is_supporting": index < case["hop"],
                }
                for index in range(6)
            ],
        }
        for case in cases
    }
    scope = {"cases": cases, "scope_sha256": paid_runner.sha256(cases),
             "train_sha256": paid_runner.sha256(records)}
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if request.url.host != "mock-provider.invalid":
            raise AssertionError("rehearsal must not contact a live provider")
        system = payload["messages"][0]["content"].casefold()
        calls.append({"max_tokens": payload["max_tokens"],
                      "enable_thinking": payload.get("enable_thinking")})
        if payload["max_tokens"] == 256:
            content = '["Which city is named?", "What does the record describe?"]'
        elif "select up to five complementary passages" in system:
            content = '{"ids":[0,1,2,3,4]}'
        else:
            content = json.dumps({
                "evidence_chain": ["The fictional record names Paris."],
                "answer": "Paris", "unanswerable": False, "cited_chunk_ids": [],
            })
        return httpx.Response(200, json={
            "model": paid_runner.PERMITTED_MODEL,
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 48, "completion_tokens": 12},
        })

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://mock-provider.invalid/v1/"
    ) as client:
        result = await paid_runner.run_integrated(
            scope=scope, records=records, work_dir=output, client=client,
            engine=_new_local_engine(), dispatch_live=False,
        )
    rows = paid_runner.read_jsonl(output / "scores.jsonl")
    captures = paid_runner.read_jsonl(output / "e47-contexts.jsonl")
    assert len(rows) == 10 and len(captures) == 6 and len(calls) == 16
    assert all(row["answer_em"] == 1 for row in rows)
    return {
        "status": "PASS",
        "scope_cases": len(cases), "score_rows": len(rows), "contexts": len(captures),
        "mock_http_requests": len(calls), "real_provider_calls": 0,
        "pilot_cost_gate": result["pilot_cost_gate"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    result = asyncio.run(run(parser.parse_args().output))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
