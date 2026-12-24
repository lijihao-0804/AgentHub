"""Operator-side join for one-shot synthetic InterviewForge trials. No browser privileges.

The caller must authenticate both producers, restrict the evidence directory, and check the
actual running release at each end. Only external.Delivery / ReviewBatch leave the operator.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import UUID4, BaseModel, ConfigDict, Field

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.external import Digest, IndependentReview, ReviewBatch
from packages.voice.profile import PRICES, RESERVATION
from scripts.interviewforge_v3_receipts import convert


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Slot(_Strict):
    """The order is the sealed paper order. Speech binds PCM and any authorized brief."""

    request_id: UUID4
    input_hash: Digest
    width: Literal[390, 1280]


class Schedule(_Strict):
    paper_hash: Digest
    rubric_hash: Digest
    protocol_hash: Digest
    channel: Literal["COACH", "INTERACTIVE_UI", "VOICE"]
    slots: tuple[Slot, ...] = Field(min_length=1, max_length=2000)

    def method_hash(self) -> str:
        for attr in ("request_id", "input_hash"):
            if len({getattr(row, attr) for row in self.slots}) != len(self.slots):
                raise ValueError("Repeated synthetic trial.")
        return canonical_json_hash({"v": 1, **self.model_dump(mode="json")})

    def bind(self, manifest: dict) -> list[dict]:
        if (
            self.method_hash() != manifest["method_hash"]
            or self.channel != manifest["channel"]
            or self.paper_hash != manifest["paper_hash"]
            or self.rubric_hash != manifest["rubric_hash"]
            or manifest["exposure_index"] != 1
            or len(self.slots) != manifest["planned"]
            or canonical_json_hash(manifest["trials"]) != manifest["trials_hash"]
        ):
            raise ValueError("Schedule does not match the registered holdout.")
        return [
            {
                "request_id": str(slot.request_id),
                "channel": self.channel,
                "plan_hash": manifest["plan_hash"],
                **{
                    k: trial[k]
                    for k in ("case_execution_key", "agent_version_id", "resolved_spec_hash")
                },
            }
            for slot, trial in zip(self.slots, manifest["trials"], strict=True)
        ]


class Observation(_Strict):
    """Restricted producer index. The file hash covers the actual evidence, not a report."""

    request_id: UUID4
    input_hash: Digest
    width: Literal[390, 1280]
    execution_id: Digest
    final_hash: Digest | None = None
    evidence_path: str
    evidence_hash: Digest
    latency_ms: int | None = Field(default=None, strict=True, ge=0, le=86_400_000)
    first_text_ms: int | None = Field(default=None, strict=True, ge=0)
    first_sound_ms: int | None = Field(default=None, strict=True, ge=0)
    reported_ms: int | None = Field(default=None, strict=True, ge=0, le=120_000)
    render_ms: int | None = Field(default=None, strict=True, ge=0)
    status: Literal["FINAL", "NO_ANSWER", "ERROR", "CANCELLED", "UNKNOWN"]
    other_account_denied: bool = Field(strict=True)
    rendered: bool | None = Field(default=None, strict=True)
    interacted: bool | None = Field(default=None, strict=True)
    released: bool | None = Field(default=None, strict=True)


def _cost(proof: dict) -> str:
    """Conservative estimates for the pinned Beijing profile, not a cash invoice."""
    m = proof["metrics"]
    if proof["kind"] == "voice":
        amount = Decimal(m["estimated_cny"])
        if not amount.is_finite() or not 0 < amount <= RESERVATION:
            raise ValueError("Voice estimate outside the frozen reservation.")
    else:
        amount = Decimal(0)
        for name in ("input", "output"):
            n = m[name + "_tokens"]
            if type(n) is not int or not 0 < n < 10**7:
                raise ValueError("Incomplete model usage.")
            amount += Decimal(PRICES[name + "_million"]) * n / 1_000_000
    return format(amount, "f")


def _check_proof(channel, slot, proof, obs):
    voice = channel == "VOICE"
    if (
        slot.request_id != obs.request_id
        or slot.input_hash != obs.input_hash
        or slot.width != obs.width
        or obs.execution_id != proof["execution_id"]
        or proof["kind"] != ("voice" if voice else "coach")
        or proof["status"] != "SUCCEEDED"
        or any(
            proof.get(k) is not True
            for k in (
                "passed",
                "terminal",
                "identity_match",
                "other_subject_denied",
                "other_conversation_denied",
            )
        )
    ):
        raise ValueError("The run is not attested for this schedule.")
    if not voice and (
        proof["input_sha256"] != slot.input_hash
        or (obs.status == "FINAL" and proof["final_output_sha256"] != obs.final_hash)
    ):
        raise ValueError("The platform and the station disagree on the delivered text.")
    if voice and proof["metrics"].get("first_sound_ms") not in (None, obs.reported_ms):
        raise ValueError("Wire and platform playback evidence disagree.")


def _required(channel, proof, obs):
    # An independent reviewer may still reject the content of a functioning component.
    checks = {"isolation": obs.other_account_denied}
    if channel == "VOICE":
        checks.update(
            evidence=obs.first_sound_ms is not None,
            isolation=(obs.other_account_denied and obs.released is True),
        )
    if channel == "INTERACTIVE_UI":
        rendered = (
            proof.get("interactive_view_present") is True
            and obs.rendered is True
            and obs.render_ms is not None
        )
        checks.update(rendered=rendered, selection=rendered and obs.interacted is True)
    return {key: "PASS" if passed else "FAIL" for key, passed in checks.items()}


def join(
    schedule: Schedule,
    manifest: dict,
    observations: dict[UUID, Observation],
    proofs: dict[UUID, dict],
    grades: list[dict] | None,
    *,
    evidence_root,
    seen: dict,
):
    """Validate a complete queue, even if some executions have no provable result.

    Trusted platform files are canonical one-record JSON, named by the preassigned UUID.
    A missing pair is reported by external.finish. A substitution invalidates the batch.
    """
    import json
    from hashlib import sha256

    requests = schedule.bind(manifest)
    if proofs.keys() != observations.keys() or not proofs.keys() <= {
        s.request_id for s in schedule.slots
    }:
        raise ValueError("Unpaired execution.")
    ah, site, controls = [], [], {}
    for slot, base in zip(schedule.slots, requests, strict=True):
        if slot.request_id not in proofs:
            continue
        proof = proofs[slot.request_id]
        obs = observations[slot.request_id]
        _check_proof(schedule.channel, slot, proof, obs)
        raw = json.dumps(proof, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
        link = dict(**base, execution_id=obs.execution_id, ah_artifact_hash=sha256(raw).hexdigest())
        ah.append(dict(**link, ah_artifact_path=f"ah/{slot.request_id}.json", status="FINAL"))
        site.append(
            dict(
                **link,
                **obs.model_dump(
                    include={
                        "evidence_path",
                        "evidence_hash",
                        "latency_ms",
                        "first_sound_ms",
                        "first_text_ms",
                        "render_ms",
                        "status",
                    }
                ),
                cost_cny=_cost(proof),
            )
        )
        if obs.status == "FINAL":
            controls[base["case_execution_key"]] = _required(schedule.channel, proof, obs)
    if grades is not None:
        combined = []
        for item in grades:
            checks = item["checks"].copy()
            for name, verdict in controls[item["case_execution_key"]].items():
                if verdict == "FAIL" or name not in checks:
                    checks[name] = verdict
            combined.append({**item, "checks": checks})
        grades = combined
    return convert(manifest, requests, ah, site, grades, evidence_root=evidence_root, seen=seen)


def independent_reviews(delivery, decisions: list[dict]) -> ReviewBatch:
    """Bind a separate sealed ballot to observed finals. No inferred second votes."""
    finals = {
        r.case_execution_key: r.evidence_hash for r in delivery.receipts if r.status == "FINAL"
    }
    items = [IndependentReview.model_validate(row) for row in decisions]
    if (
        len(items) != len({x.review_hash for x in items})
        or len(items) != len({x.case_execution_key for x in items})
        or any(finals.get(x.case_execution_key) != x.evidence_hash for x in items)
    ):
        raise ValueError("Unbound independent review.")
    return ReviewBatch(plan_hash=delivery.plan_hash, reviews=items)
