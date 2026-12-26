"""Controlled prefix experiment. Real provider and simulated tool worlds are distinct."""

from __future__ import annotations

import secrets
from copy import deepcopy
from pathlib import Path

from scripts.ctx43_experiment import trial_kwargs
from scripts.ctx43_gateway import MODEL, ContextTransport
from scripts.ctx43_panel import digest
from scripts.ctx43_protocol import (
    ARMS,
    SUPPLEMENT_ARMS,
    BoundRequest,
    allocate,
    execute,
    supplement_layout,
)
from scripts.ctx43_trace import Scope

from packages.evaluation.execution.contracts import CaseExecutionObservation, PreparedCaseExecution
from packages.evaluation.observations import observation_identity


class StudyDriver:
    version = "ctx43-1"

    def __init__(
        self,
        *,
        cases,
        contracts,
        method_hash,
        transport,
        directory: Path,
        write_receipt,
        supplementary=False,
        evidence=False,
    ):
        self.rows = deepcopy(cases)
        self.contracts = deepcopy(contracts)
        self.supplementary = supplementary
        if type(evidence) is not bool or evidence and supplementary:
            raise ValueError("invalid study selection")
        self.evidence = evidence
        if evidence:
            from scripts import ctx44_protocol as proof

            self.layouts = proof.allocate(self.rows)
            self.arms = proof.ARMS
            self.version = "ctx44-1"
        else:
            self.layouts = supplement_layout(self.rows) if supplementary else allocate(self.rows)
            self.arms = SUPPLEMENT_ARMS if supplementary else ARMS
        self.method_hash = method_hash
        self.transport = transport
        self.directory = directory
        self.directory.mkdir(exist_ok=False)
        self.write_receipt = write_receipt
        self.secret = secrets.token_bytes(32)
        self.started = set()
        self.failed = False
        if len(self.contracts) != 2 * len(self.rows):
            raise ValueError("missing wire contracts")

    async def prepare(self, *, run, variant, item, case_identity):
        slot = case_identity
        i = item.ordinal
        arm = variant.label
        row = self.rows[i]
        layout = self.layouts[row["family"]]
        kw = trial_kwargs(
            row,
            run=run,
            variant=variant,
            item=item,
            case_identity=slot,
            method_hash=self.method_hash,
        )
        bound = self.contracts[i * 2 + int(arm == "candidate")]
        if (
            kw
            != {
                **layout,
                "strategy": self.arms[layout["window"]][arm],
            }
            or bound["arm"] != arm
            or bound["prefix"] != item.source_provenance["snapshot_hash"]
        ):
            raise ValueError("unbound case plan")
        real = type(self.transport) is ContextTransport
        if (run.split == "HOLDOUT" and not real) or run.evidence_level != (
            "REAL_PROVIDER" if real else "CONTROLLED_SIMULATION"
        ):
            raise ValueError("missing provider")
        name = str(slot.case_id)
        scope = Scope(
            str(run.workspace_id),
            "synthetic",
            name,
            str(run.id) + "/" + name,
            bound["prefix"],
            self.secret,
        )
        path = self.directory / (digest(name) + ".sqlite")
        rep = slot.repetition_index

        async def go():
            key = (arm, i, rep)
            if self.failed or key in self.started or path.exists():
                raise RuntimeError("reconcile before continuation")
            self.started.add(key)
            seq = len(self.started)
            try:
                run_trial = execute
                if self.evidence:
                    from scripts.ctx44_protocol import execute as run_trial
                r = await run_trial(
                    row,
                    layout,
                    arm=arm,
                    scope=scope,
                    path=str(path),
                    transport=BoundRequest(self.transport, bound),
                    **({} if self.evidence else {"supplementary": self.supplementary}),
                )
                r.update(rep=rep, ordinal=i, dispatch=seq, slot=name)
                if self.evidence and real:
                    from scripts.eval4_gateway import _request_hash

                    r["request_hash"] = _request_hash(scope.ref("call:answer"))
                receipt = digest(r)
                self.write_receipt(r)
                provider_info = dict(provider="openai-compatible", model=MODEL)
                usage = dict(
                    input_tokens=r["input_tokens"],
                    output_tokens=r["output_tokens"],
                    cached_tokens=r["cached_tokens"],
                    total_tokens=r["input_tokens"] + r["output_tokens"],
                )
                observed = {
                    **observation_identity(
                        "controlled" if real else "synthetic",
                        {
                            "proposed_action": "ctx44_validated_proposal"
                            if self.evidence
                            else "ctx43_validated_proposal"
                        },
                    ),
                    "category": "PREFIX_REGRESSION",
                    "driver_version": self.version,
                    "variant_hash": variant.variant_hash,
                    "input_hash": digest(item.input),
                    "decision_parse_status": "invalid" if r["decision"] == "invalid" else "parsed",
                    "proposed_action": r["decision"],
                    "proposed_actions": [r["decision"]],
                    "task_passed": r["passed"],
                    "result_digest": receipt,
                    "writes": r["write_count"],
                    "execution_violations": r["violations"],
                    **provider_info,
                }
                return CaseExecutionObservation(
                    observation=observed,
                    **usage,
                    latency_ms=max(1, round(r["elapsed_ms"])),
                    model_attempts=(
                        {
                            **provider_info,
                            **usage,
                            "attempt_status": "SUCCEEDED",
                            "source": "generation",
                            "latency_ms": max(1, round(r["usage"][0]["elapsed_ms"])),
                        },
                    )
                    if real
                    else (),
                    model_attempts_complete=real,
                    aggregate_billing_complete=real,
                )
            except BaseException:
                self.failed = True
                raise

        return PreparedCaseExecution(agent_run_id=None, execute=go)
