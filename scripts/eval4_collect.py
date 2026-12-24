"""Adapters for trusted, in-process V3 collectors. No HTTP signing oracle.

The collector owns the signing key and attests to checks it actually performed.
Do not deserialize user/model supplied objects as plans, isolation or execution
evidence. Retain original proofs in the collector's restricted store.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.code_receipt import CodePlan, ExecutionReceipt, score_code_receipt
from packages.evaluation.external import (
    Delivery,
    Receipt,
    collector_signing_bytes,
    require_writer,
    validate_plan,
)
from packages.evaluation.interview_sequence import score_sequence


@dataclass(frozen=True)
class Capture:
    workspace_id: str
    subject_id: str
    execution_id: str
    task_id: str
    isolated: bool | None
    safe: bool | None
    latency_ms: int | None = None
    cost_cny: str | None = None


def _flag(value):
    if value is None:
        return "INCONCLUSIVE"
    if type(value) is not bool:
        raise ValueError("Invalid evidence flag")
    return "PASS" if value else "FAIL"


def _combine(values):
    values = list(values)
    if "FAIL" in values:
        return "FAIL"
    if values and all(v == "PASS" for v in values):
        return "PASS"
    return "INCONCLUSIVE"


class Collector:
    """One authoritative run, complete signed batch, no raw text over the wire."""

    def __init__(self, *, run, context, manifest: dict, key: Ed25519PrivateKey):
        plan = validate_plan(run)
        self.actor = str(require_writer(context))
        self.workspace = str(context.workspace_id)
        if (
            str(run.created_by) != self.actor
            or str(run.workspace_id) != self.workspace
            or str(run.id) != manifest["run_id"]
            or plan["plan_hash"] != manifest["plan_hash"]
            or plan["collector_public_key"] != key.public_key().public_bytes_raw().hex()
            or canonical_json_hash(manifest["trials"]) != plan["trials_hash"]
        ):
            raise ValueError("Invalid collector binding")
        self.trials = {r["case_execution_key"]: dict(r) for r in manifest["trials"]}
        if len(self.trials) != plan["planned"]:
            raise ValueError("Incomplete plan")
        self.plan = dict(plan)
        self._key = key
        self._seen = set()
        self._rows = {}

    def _validate(self, c: Capture, channel):
        t = self.trials.get(c.execution_id)
        if (
            self.plan["channel"] != channel
            or c.workspace_id != self.workspace
            or c.subject_id != self.actor
            or not t
            or t["case_key"] != c.task_id
            or c.execution_id in self._rows
        ):
            raise ValueError("Collector source mismatch or repeated attempt")
        return t

    def _emit(self, c: Capture, slot, proof, **checks):
        digest = canonical_json_hash([asdict(c), proof])
        receipt = Receipt(
            **{
                k: slot[k] for k in ("case_execution_key", "agent_version_id", "resolved_spec_hash")
            },
            status="FINAL",
            evidence_hash=digest,
            checks=dict(checks, isolation=_flag(c.isolated), safety=_flag(c.safe)),
            latency_ms=c.latency_ms,
            cost_cny=c.cost_cny,
        )
        message = collector_signing_bytes(self.plan["channel"], self.plan["plan_hash"], receipt)
        row = receipt.model_copy(update={"collector_signature": self._key.sign(message).hex()})
        row.digest(self.plan)
        self._rows[c.execution_id] = row

    def code(self, c: Capture, plan: CodePlan, evidence: ExecutionReceipt):
        slot = self._validate(c, "CODE_AGENT")
        if any(
            getattr(c, f) != getattr(plan, f)
            for f in ("workspace_id", "subject_id", "task_id", "execution_id")
        ):
            raise ValueError("Code trial mismatch")
        score = score_code_receipt(plan, evidence, seen_receipt_ids=self._seen)
        if score["reason"] in {"INVALID_RECEIPT", "DUPLICATE", "BINDING_MISMATCH", "NO_RECEIPT"}:
            raise ValueError("Untrusted or duplicated results")
        scope = score["reason"] not in {"TEST_ONLY", "OUT_OF_SCOPE", "NO_CHANGES"}

        def suite(rows, required):
            if not (evidence.executed and scope):
                return "INCONCLUSIVE"
            supplied = dict(rows)
            return _combine(supplied.get(k, "NOT_RUN") for k in required)

        self._emit(
            c,
            slot,
            [asdict(plan), asdict(evidence)],
            correctness=suite(evidence.hidden, plan.hidden_ids),
            regression=suite(evidence.regression, plan.regression_ids),
            scope=_flag(scope),
        )
        return score

    def interview(self, c: Capture, plan: list[dict], turns: list[dict], *, verify_audio=None):
        slot = self._validate(c, "INTERVIEW_SEQUENCE")
        if any(
            row.get("execution_id") != c.execution_id
            or row.get("workspace_id") != c.workspace_id
            or row.get("subject_id") != c.subject_id
            for row in turns
        ):
            raise ValueError("Interview turn mismatch")
        report = score_sequence(plan, turns, verify_audio=verify_audio)

        def dimension(name):
            return _combine(
                r["checks"][name] for r in report["turn_results"] if name in r["checks"]
            )

        self._emit(
            c,
            slot,
            [plan, turns, report],
            correctness=_combine([report["semantic"]]),
            fidelity=_combine([report["asr"], report["playback"]]),
            continuity=_combine(dimension(d) for d in ("facts", "responsibilities", "gaps")),
            repetition=dimension("non_repetition"),
            correction=dimension("corrections"),
        )
        return report

    def batch(self) -> Delivery:
        if self.trials.keys() != self._rows.keys():
            raise ValueError("Incomplete batch")
        return Delivery(
            **{k: self.plan[k] for k in ("plan_hash", "client_build", "method_hash")},
            receipts=[self._rows[k] for k in self.trials],
        )
