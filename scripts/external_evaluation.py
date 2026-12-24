"""Synthetic external evaluations. See docs/deployment/external-evaluation.md."""

import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.evaluation.external import (
    MAX_TRIALS,
    MILESTONES,
    REQUIRED,
    Check,
    Delivery,
    Digest,
    ExternalPlan,
    Milestone,
    Receipt,
    ReviewBatch,
    Verdict,
)
from scripts import coach_evaluation as coach


class Trial(BaseModel):
    case_execution_key: Digest
    agent_version_id: UUID
    resolved_spec_hash: Digest
    variant_id: UUID
    repetition_index: int = Field(strict=True, ge=0)
    case_key_hash: Digest


class Manifest(BaseModel):
    run_id: UUID
    plan_hash: Digest
    plan: ExternalPlan
    expires_at: datetime
    trials: list[Trial] = Field(min_length=1, max_length=MAX_TRIALS)


class Grade(BaseModel):
    """Local executor's explicit join and independent assessments, keyed by Coach Run."""

    model_config = ConfigDict(extra="forbid")
    case_execution_key: Digest
    resolved_spec_hash: Digest
    checks: dict[Check, Verdict] = Field(default_factory=dict)
    latency_ms: int | None = Field(default=None, strict=True)
    cost_cny: str | None = None


class Ack(BaseModel):
    run_id: UUID
    status: Literal["RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"]


class Counts(Ack):
    accepted: int = Field(strict=True, ge=0)
    duplicates: int = Field(strict=True, ge=0)


class ReportRow(BaseModel):
    """Allow only structured receipt data, never raw keys, prompts or answers."""

    variant_id: UUID
    repetition_index: int = Field(strict=True, ge=0)
    status: Literal["PENDING", "FINAL", "NO_ANSWER", "ERROR", "CANCELLED", "UNKNOWN"]
    verdict: Verdict | None
    reason: str | None = Field(pattern=r"^[a-zA-Z0-9_.-]{1,100}$")
    latency_ms: int | None = Field(strict=True, ge=0)
    milestones: dict[Milestone, Annotated[int, Field(strict=True, ge=0, le=86_400_000)]] = Field(
        default_factory=dict
    )
    cost_cny: str | None = Field(pattern=r"^[0-9]+(?:\.[0-9]+)?(?:E[+-]?[0-9]+)?$")
    evidence_hash: Digest | None
    checks: dict[Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.-]{1,100}$")], Verdict]
    case_execution_key: Digest | None = None
    review_verdict: Verdict | None = None
    review_hash: Digest | None = None


def require(condition):
    if not condition:
        raise ValueError


def read_json(path):
    require(path.is_file())
    with path.open("rb") as stream:
        raw = stream.read(8_000_001)
    require(len(raw) <= 8_000_000)
    return json.loads(
        raw.decode("utf-8-sig"),
        object_pairs_hook=coach._unique_object,
        parse_constant=coach._reject_constant,
    )


def save(path, model):
    data = model.model_dump(mode="json")
    # Repeating a successful export is safe. Never replace an unrelated file.
    if path.exists():
        require(canonical_json(read_json(path)) == canonical_json(data))
        return
    with path.open("x", encoding="utf-8") as stream:
        stream.write(canonical_json(data) + "\n")


def manifest(response, plan):
    require(response["schema"] == "external-evaluation-v1")
    require(all(response[k] == v for k, v in plan.model_dump(mode="json").items()))
    trials = response["trials"]
    require(response["planned"] == len(trials))
    require(response["trials_hash"] == canonical_json_hash(trials))
    require(len({t["case_execution_key"] for t in trials}) == len(trials))
    # No free-text keys, dataset contents or unrecognized response fields in local exports.
    return Manifest(
        run_id=response["run_id"],
        plan_hash=response["plan_hash"],
        plan=plan,
        expires_at=response["expires_at"],
        trials=[
            Trial.model_validate({**t, "case_key_hash": canonical_json_hash(t["case_key"])})
            for t in trials
        ],
    )


def convert_coach(binding: Manifest, source: dict, grades: dict) -> Delivery:
    """One synthetic Coach v2 turn per trial. Integrity alone supplies no quality labels."""
    require(binding.plan.channel in ("COACH", "INTERACTIVE_UI"))
    require(source["schema_version"] == 2 and coach.evaluate(source, synthetic=True)["passed"])
    require(set(grades) == {t["platform"]["run_id"] for t in source["turns"]})
    trials = {t.case_execution_key: t for t in binding.trials}
    require(len(trials) == len(binding.trials))
    receipts = []
    for turn in source["turns"]:
        platform = turn["platform"]
        run_id = platform["run_id"]
        grade = Grade.model_validate(grades[run_id])
        trial = trials.pop(grade.case_execution_key)
        require(str(trial.agent_version_id) == platform["agent_version_id"])
        require(grade.resolved_spec_hash == trial.resolved_spec_hash)
        require(
            platform.get("resolved_spec_hash", grade.resolved_spec_hash) == grade.resolved_spec_hash
        )
        # Regrading or remapping the same turn must not mint independent evidence.
        evidence = {"coach_v2_turn": turn}
        receipts.append(
            Receipt(
                **grade.model_dump(),
                agent_version_id=trial.agent_version_id,
                evidence_hash=canonical_json_hash(evidence),
                status="FINAL",
            )
        )
    return Delivery(
        plan_hash=binding.plan_hash,
        client_build=binding.plan.client_build,
        method_hash=binding.plan.method_hash,
        receipts=receipts,
    )


def origin(value: str) -> str:
    # Bare trusted origins only. No DNS names, including localhost, over cleartext.
    require(re.fullmatch(r"https?://(?:[A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?/?", value))
    url = httpx.URL(value)
    require(url.host and (url.port is None or 1 <= url.port <= 65535))
    require(url.scheme == "https" or url.host in ("127.0.0.1", "::1"))
    return str(url).rstrip("/")


def request(args, path, payload=None):
    base = origin(os.environ["AGENTHUB_API_ORIGIN"])
    token = os.environ["AGENTHUB_ACCESS_TOKEN"]
    require(re.fullmatch(r"[!-~]+", token))
    url = f"{base}/api/v1/workspaces/{args.workspace}/evaluation/{path}"
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=30.0) as client:
        response = client.request(
            "GET" if payload is None else "POST",
            url,
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
        )
        response.raise_for_status()
        return response.json()


def report_summary(data):
    # Only numeric aggregates are allowed through this projection.
    summary = data["summary"]
    fields = (
        "planned",
        "reported",
        "finals",
        "passed",
        "failed",
        "unknown",
        "missing",
        "strict_rate",
        "completion_rate",
        "conditional_rate",
        "p50_ms",
        "p95_ms",
        "latency_count",
    )
    result = {key: summary[key] for key in fields}
    # Older reports have no review projection. Never infer votes or counts locally.
    for key in (
        "reviewed",
        "confirmed_passed",
        "confirmed_strict_rate",
        "disagreements",
        "unreviewed",
        "review_differences",
        "one_inconclusive",
        "both_inconclusive",
    ):
        if key in summary:
            result[key] = summary[key]
    require(all(x is None or type(x) in (int, float) for x in result.values()))
    if "review_matrix" in summary:
        matrix = summary["review_matrix"]
        labels = {"PASS", "FAIL", "INCONCLUSIVE"}
        require(isinstance(matrix, dict) and matrix.keys() == labels)
        require(all(isinstance(v, dict) and v.keys() == labels for v in matrix.values()))
        counts = [n for row in matrix.values() for n in row.values()]
        require(all(type(n) is int and n >= 0 for n in counts))
        require(sum(counts) == result.get("reviewed") and sum(counts) <= result["planned"])
        result["review_matrix"] = matrix
    if "milestones" in summary:
        timings = summary["milestones"]
        require(isinstance(timings, dict))
        require(timings.keys() <= set(MILESTONES.get(data.get("channel"), ())))
        result["milestones"] = {}
        for name, values in timings.items():
            n = values["count"]
            require(type(n) is int and 0 <= n <= summary["planned"])
            pair = [values["p50_ms"], values["p95_ms"]]
            if n:
                require(all(type(ms) is int and 0 <= ms <= 86_400_000 for ms in pair))
                require(pair[0] <= pair[1])
            else:
                require(pair == [None, None])
            result["milestones"][name] = {"count": n, "p50_ms": pair[0], "p95_ms": pair[1]}
    for key in ("cost_cny", "cost_per_pass_cny", "cost_per_confirmed_pass_cny"):
        if key == "cost_per_confirmed_pass_cny" and key not in summary:
            continue
        amount = summary[key]
        require(amount is None or re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:E[+-]?[0-9]+)?", amount))
        result[key] = amount
    return result


def execute(args):
    if args.command == "convert-coach":
        binding = Manifest.model_validate(read_json(args.manifest))
        delivery = convert_coach(binding, read_json(args.coach), read_json(args.grades))
        save(args.out, delivery)
        return {
            "run_id": str(binding.run_id),
            "verdicts": [r.verdict(binding.plan.channel)[0] for r in delivery.receipts],
            "source": "external_self_report",
        }
    if args.command == "register":
        plan = ExternalPlan.model_validate(read_json(args.plan))
        # Registration consumes an experiment run. Catch output collisions first.
        require(args.out.parent.is_dir() and not args.out.is_symlink())
        if args.out.exists():
            require(Manifest.model_validate(read_json(args.out)).plan == plan)
        result = request(
            args, f"experiments/{args.experiment}/external-runs", plan.model_dump(mode="json")
        )
        binding = manifest(result, plan)
        save(args.out, binding)
        return {
            "run_id": str(binding.run_id),
            "plan_hash": binding.plan_hash,
            "planned": len(binding.trials),
            "required_checks": sorted(REQUIRED[plan.channel]),
        }

    path = f"experiment-runs/{args.run}/external-results"
    if args.command == "review":
        # No report lookup or generated verdicts. The reviewer supplies the entire ballot.
        batch = ReviewBatch.model_validate(read_json(args.file))
        size = len(batch.reviews)
        evidence = {r.evidence_hash for r in batch.reviews}
        artifacts = {r.review_hash for r in batch.reviews}
        require(len({r.case_execution_key for r in batch.reviews}) == size)
        require(len(evidence) == len(artifacts) == size and artifacts.isdisjoint(evidence))
        result = request(args, path + "/reviews", batch.model_dump(mode="json"))
        ack = Counts.model_validate(result)
        require(ack.status != "RUNNING" and ack.accepted + ack.duplicates == size)
    elif args.command == "deliver":
        delivery = Delivery.model_validate(read_json(args.file))
        require(len({r.case_execution_key for r in delivery.receipts}) == len(delivery.receipts))
        require(len({r.evidence_hash for r in delivery.receipts}) == len(delivery.receipts))
        result = request(args, path, delivery.model_dump(mode="json"))
        ack = Counts.model_validate(result)
        require(ack.accepted + ack.duplicates == len(delivery.receipts))
    elif args.command == "finish":
        digest = TypeAdapter(Digest).validate_python(args.plan_hash)
        ack = Ack.model_validate(request(args, path + "/finish", {"plan_hash": digest}))
    else:
        result = request(args, path)
        ack = Ack.model_validate(result)
    require(ack.run_id == args.run)
    output = ack.model_dump(mode="json")
    if args.command == "report":
        output["source"] = "external_self_report"
        output["native_gate_eligible"] = False
        output["plan_hash"] = TypeAdapter(Digest).validate_python(result["plan_hash"])
        output["summary"] = report_summary(result)
        if args.rows:
            output["rows"] = [
                {
                    "case_key_hash": canonical_json_hash(row["case_key"]),
                    **ReportRow.model_validate(row).model_dump(mode="json", exclude_unset=True),
                }
                for row in result["rows"]
            ]
    return output


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally echoes unknown arguments, including accidental credentials.
        self.exit(2, "Invalid arguments. Use --help. Credentials belong in the environment.\n")


def main(argv=None):
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--synthetic",
        required=True,
        action="store_true",
        help="Confirm the experiment and artifacts are synthetic only.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("register", "deliver", "review", "report", "finish", "convert-coach"):
        help_text = (
            "Submit independently authored reviews for delivered finals of a closed run."
            if name == "review"
            else None
        )
        cmd = commands.add_parser(name, allow_abbrev=False, description=help_text)
        if name != "convert-coach":
            cmd.add_argument("--workspace", required=True, type=UUID)
        if name == "register":
            cmd.add_argument("--experiment", required=True, type=UUID)
            cmd.add_argument("--plan", required=True, type=Path)
        elif name == "convert-coach":
            for flag in ("--manifest", "--coach", "--grades"):
                cmd.add_argument(flag, required=True, type=Path)
        else:
            cmd.add_argument("--run", required=True, type=UUID)
        if name in ("register", "convert-coach"):
            cmd.add_argument("--out", required=True, type=Path)
        elif name in ("deliver", "review"):
            cmd.add_argument("--file", required=True, type=Path)
        elif name == "finish":
            cmd.add_argument("--plan-hash", required=True)
        elif name == "report":
            cmd.add_argument(
                "--rows", action="store_true", help="Include redacted receipt details."
            )
    args = parser.parse_args(argv)
    try:
        print(canonical_json(execute(args)))
    except httpx.HTTPStatusError as exc:
        print(f"External evaluation HTTP {exc.response.status_code}. No retry.", file=sys.stderr)
        if args.command == "register" and exc.response.status_code in (409, 422):
            print(
                "Check plan identity and budget. External runs do not support "
                "case_timeout_seconds or max_tokens.",
                file=sys.stderr,
            )
        return 1
    except httpx.HTTPError:
        print("Transport failure. Check original request before retrying.", file=sys.stderr)
        return 1
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        AttributeError,
        RecursionError,
        OverflowError,
        httpx.InvalidURL,
    ):
        print("Check configuration, JSON, plan bindings and output path.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
