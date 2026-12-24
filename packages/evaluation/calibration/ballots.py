"""Per-reviewer ballots. Recompute under the existing row lock before accepting votes."""

from typing import Literal
from uuid import UUID

from pydantic import Field

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.calibration.assigned import eligible, with_receipt
from packages.evaluation.calibration.models import JudgeCalibrationRun
from packages.evaluation.calibration.reviews import Labels, ReviewService, conflict, conflicts

Stage = Literal["WAIT", "DONE", "REVIEW", "RESOLVE"]


class Ballot(Labels):
    packet_id: str = Field(pattern="^[a-f0-9]{64}$")


def _eligibility(run: JudgeCalibrationRun, actor: UUID) -> tuple[Stage, set[str]]:
    data = run.review_set
    if "assigned_panel" in data:
        stage = "RESOLVE" if len(data["reviews"]) == 2 else "REVIEW"
        if run.status != "LABELING" or not eligible(data, actor, stage):
            return "WAIT", set()
    if run.status != "LABELING":
        return "DONE", set()
    if str(actor) in data["reviews"]:
        return "WAIT", set()
    creator = str(actor) == data["creator"]
    if len(data["reviews"]) == 2:
        disputed = set(conflicts(data))
        if not creator or not disputed:
            return "RESOLVE", disputed
    elif not creator:
        return "REVIEW", {s["key"] for s in data["samples"]}
    return "WAIT", set()


def _project(run: JudgeCalibrationRun, actor: UUID) -> tuple[dict, dict]:
    stage, keys = _eligibility(run, actor)
    return _render(run, actor, stage, keys)


def _render(
    run: JudgeCalibrationRun, actor: UUID, stage: Stage, keys: set[str]
) -> tuple[dict, dict]:
    data = run.review_set
    rubric = {k: data["rubric"][k] for k in ("name", "version", "dimensions", "reference_required")}
    # Do not bind to the other reviewer's ballot. Its arrival may not
    # invalidate a still-independent in-progress review or disclose its votes.
    binding = [str(run.workspace_id), str(run.id), str(actor), run.dataset_hash, stage, rubric]
    if "assigned_panel" in data:
        binding.extend([data["assigned_panel"], data["assigned_at"], data["creator"]])
    mapping = {}
    rows = []
    for index, s in enumerate(data["samples"]):
        if s["key"] not in keys:
            continue
        slot = canonical_json_hash([binding, index])
        mapping[slot] = s["key"]
        rows.append(
            dict(slot=slot, prompt=s["prompt"], answer=s["answer"], reference=s.get("reference"))
        )
    rows.sort(key=lambda row: row["slot"])
    return dict(
        stage=stage, packet_id=canonical_json_hash([binding, rows]), rubric=rubric, samples=rows
    ), mapping


def packet(run: JudgeCalibrationRun, actor: UUID) -> dict:
    return _project(run, actor)[0]


async def submit(service: ReviewService, run_id: UUID, actor: UUID, payload: Ballot) -> None:
    run = await service.get(run_id, lock=True)
    current, slots = _project(run, actor)
    if (
        current["stage"] not in ("REVIEW", "RESOLVE")
        or current["packet_id"] != payload.packet_id
        or slots.keys() != payload.labels.keys()
    ):
        raise conflict("This ballot cannot be submitted. Reload the current review.")
    labels = Labels(labels={slots[k]: v for k, v in payload.labels.items()})
    data = run.review_set
    if "assigned_panel" in data:
        try:
            data = with_receipt(data, actor, current["stage"], payload.packet_id, labels.labels)
        except (KeyError, TypeError, ValueError):
            raise conflict("This ballot cannot be submitted. Reload the current review.") from None
    apply = service._review_locked if current["stage"] == "REVIEW" else service._adjudicate_locked
    await apply(run, actor, labels, data)
