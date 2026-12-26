"""Controlled prefix experiment. Real provider and simulated tool worlds are distinct."""

from __future__ import annotations

import secrets
from copy import deepcopy
from pathlib import Path

from scripts.ctx43_experiment import (
    _arms,
    _evidence_protocol,
    _resolved_prompts,
    _valid_evidence,
    trial_kwargs,
)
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
from scripts.ctx43_trial import PROMPT

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.execution.contracts import CaseExecutionObservation, PreparedCaseExecution
from packages.evaluation.observations import observation_identity


class _LinkedRequest(BoundRequest):
    """Bind the metered answer ID and arm prompt even if a wire was misbuilt."""

    def __init__(self, transport, contract, answer_id, *, prompts=None, study=None):
        super().__init__(transport, contract)
        self.answer_id = answer_id
        self.context_digest = contract.get("context")
        self.study = study or ("ctx45" if prompts is None else "ctx46")
        self.prompt = PROMPT if prompts is None else prompts[contract["arm"]]

    async def request(self, key, messages, *, window, reserve):
        if (
            key != self.answer_id
            or not messages
            or messages[0] != {"role": "system", "content": self.prompt}
            or (
                self.study in ("ctx48", "ctx49", "ctx50")
                and digest(messages[1:]) != self.context_digest
            )
            or any(m.get("role") != "user" for m in messages[1:])
        ):
            raise ValueError(f"unbound {self.study} answer")
        return await super().request(key, messages, window=window, reserve=reserve)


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
        if (
            type(supplementary) is not bool
            or not _valid_evidence(evidence)
            or (evidence and supplementary)
        ):
            raise ValueError("invalid study selection")
        self.evidence = evidence
        self.prompts = None
        if evidence in ("ctx46", "ctx47", "ctx48", "ctx49", "ctx50"):
            self.arms = _arms(False, evidence)
            self.prompts = _resolved_prompts(evidence)
            self.layouts = _evidence_protocol(evidence).allocate(self.rows)
            if evidence in ("ctx47", "ctx48", "ctx49", "ctx50"):
                _evidence_protocol(evidence).check_write_keys(self.rows)
            self.version = f"{evidence}-1"
        elif evidence == "ctx45":
            from scripts import ctx45_protocol as linked_protocol

            method = linked_protocol.METHOD
            arms = {1536: {"baseline": "state", "candidate": "linked"}}
            if (
                method.get("version") != "ctx45-1"
                or linked_protocol.ARMS != arms
                or method.get("arms") != {"1536": arms[1536]}
                or linked_protocol.PROMPT != PROMPT
                or method.get("prompt") != digest(PROMPT)
                or method.get("candidate_prompt") != digest(PROMPT)
            ):
                raise ValueError("invalid ctx45 method")
            self.layouts = linked_protocol.allocate(self.rows)
            self.arms = arms
            self.version = "ctx45-1"
        elif evidence:
            from scripts import ctx44_protocol as proof

            self.layouts = proof.allocate(self.rows)
            self.arms = proof.ARMS
            self.version = "ctx44-1"
        else:
            self.layouts = supplement_layout(self.rows) if supplementary else allocate(self.rows)
            self.arms = SUPPLEMENT_ARMS if supplementary else ARMS
        self.method_hash = method_hash
        self.transport = transport
        self._initial_transport = transport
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
        study = self.evidence
        resolved = study in ("ctx46", "ctx47", "ctx48", "ctx49", "ctx50")
        linked = resolved or study == "ctx45"
        if linked and (
            type(i) is not int
            or not 0 <= i < len(self.rows)
            or arm not in ("baseline", "candidate")
            or canonical_json_hash(self.contracts) != variant.variant_metadata["contracts_hash"]
        ):
            raise ValueError(f"unbound {self.evidence} contracts")
        row = deepcopy(self.rows[i])
        layout = self.layouts[row["family"]]
        kw = trial_kwargs(
            row,
            run=run,
            variant=variant,
            item=item,
            case_identity=slot,
            method_hash=self.method_hash,
            supplementary=self.supplementary,
            evidence=self.evidence,
        )
        contract_index = i * 2 + int(arm == "candidate")
        bound = self.contracts[contract_index]
        if resolved:
            frozen_wire = canonical_json_hash(bound)
            frozen_method = variant.variant_metadata["protocol_hash"]
            frozen_layout = deepcopy(layout)
            frozen_variant = canonical_json_hash(variant.variant_metadata)
        if (
            kw
            != {
                **layout,
                "strategy": self.arms[layout["window"]][arm],
            }
            or bound["arm"] != arm
            or (linked and bound["window"] != layout["window"])
            or bound["prefix"] != item.source_provenance["snapshot_hash"]
        ):
            raise ValueError("unbound case plan")
        transport = self.transport
        real = type(transport) is ContextTransport
        if (run.split == "HOLDOUT" and not real) or run.evidence_level != (
            "REAL_PROVIDER" if real else "CONTROLLED_SIMULATION"
        ):
            raise ValueError("missing provider")
        workspace = str(run.workspace_id)

        def verify_transport():
            if (
                self.transport is not transport
                or transport is not self._initial_transport
                or str(run.workspace_id) != workspace
                or (type(transport) is ContextTransport) != real
            ):
                raise ValueError("unbound ctx47 transport")
            if real:
                if (
                    run.split != "HOLDOUT"
                    or run.evidence_level != "REAL_PROVIDER"
                    or transport.verify_trial(workspace) is not True
                ):
                    raise ValueError("unbound ctx47 provider")
            elif (
                run.split != "DEV"
                or run.evidence_level != "CONTROLLED_SIMULATION"
                or isinstance(transport, ContextTransport)
            ):
                raise ValueError("invalid ctx47 simulation")

        if study in ("ctx47", "ctx48", "ctx49", "ctx50"):
            verify_transport()
        run_subject = None
        if study == "ctx50":
            if not run.created_by:
                raise ValueError("Missing native owner")
            run_subject = digest([workspace, str(run.created_by), str(run.id)])
        name = str(slot.case_id)
        scope = Scope(
            workspace,
            "synthetic",
            name,
            str(run.id) + "/" + name,
            bound["prefix"],
            self.secret,
        )
        path = self.directory / (digest(name) + ".sqlite")
        rep = slot.repetition_index
        if study in ("ctx49", "ctx50"):
            variant_digest = variant.variant_hash
            frozen_identity = (
                slot.variant_id,
                slot.item_id,
                slot.run_id,
                slot.owner,
                slot.generation,
            )

        def recheck():
            if (
                study == "ctx50"
                and digest([str(run.workspace_id), str(run.created_by), str(run.id)]) != run_subject
            ):
                raise ValueError("Native ownership changed before execution")
            if (
                variant.variant_hash != variant_digest
                or self.rows[i] != row
                or digest(self.rows[i]) != digest(row)
                or name != str(slot.case_id)
                or rep != slot.repetition_index
                or item.ordinal != i
                or arm != variant.label
                or frozen_identity
                != (slot.variant_id, slot.item_id, slot.run_id, slot.owner, slot.generation)
                or kw
                != trial_kwargs(
                    row,
                    run=run,
                    variant=variant,
                    item=item,
                    case_identity=slot,
                    method_hash=self.method_hash,
                    supplementary=self.supplementary,
                    evidence=study,
                )
            ):
                raise ValueError("Case changed after preparation")

        async def go():
            key = (arm, i, rep)
            if self.failed or key in self.started or path.exists():
                raise RuntimeError("reconcile before continuation")
            self.started.add(key)
            seq = len(self.started)
            try:
                if study in ("ctx49", "ctx50"):
                    recheck()
                run_trial = execute
                if linked:
                    if resolved:
                        protocol = _evidence_protocol(study)
                        if self.prompts != _resolved_prompts(study) or bound["arm"] != arm:
                            raise ValueError(f"unbound {study} prompt")
                        if (
                            canonical_json_hash(bound) != frozen_wire
                            or canonical_json_hash(variant.variant_metadata) != frozen_variant
                            or variant.label != arm
                            or canonical_json_hash(protocol.METHOD) != frozen_method
                            or _arms(False, study) != self.arms
                            or self.contracts[contract_index] != bound
                            or layout != frozen_layout
                            or self.evidence != study
                        ):
                            raise ValueError(f"unbound {study} contracts")
                        run_trial = protocol.execute
                    else:
                        from scripts.ctx45_protocol import execute as run_trial

                    if study in ("ctx47", "ctx48", "ctx49", "ctx50"):
                        verify_transport()
                    request = _LinkedRequest(
                        transport
                        if study in ("ctx47", "ctx48", "ctx49", "ctx50")
                        else self.transport,
                        bound,
                        scope.ref("call:answer"),
                        prompts=self.prompts,
                        study=study,
                    )
                else:
                    request = BoundRequest(self.transport, bound)
                if self.evidence and not linked:
                    from scripts.ctx44_protocol import execute as run_trial
                r = await run_trial(
                    row,
                    layout,
                    arm=arm,
                    scope=scope,
                    path=str(path),
                    transport=request,
                    **({} if self.evidence else {"supplementary": self.supplementary}),
                )
                if linked and (
                    not request.called or len(r["usage"]) != 1 or r["usage"][0]["stage"] != "answer"
                ):
                    raise ValueError(f"missing single {self.evidence} answer")
                r.update(rep=rep, ordinal=i, dispatch=seq, slot=name)
                if self.evidence and real:
                    from scripts.eval4_gateway import _request_hash

                    r["request_hash"] = _request_hash(scope.ref("call:answer"))
                if study == "ctx50":
                    recheck()
                    r.update(run_id=str(run.id), subject=run_subject)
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
                        {"proposed_action": self.version.split("-")[0] + "_validated_proposal"},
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
