"""Manager-declared appointments. No external verification of people or credentials."""

import re
from datetime import UTC, datetime
from typing import Annotated, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.calibration.models import JudgeCalibrationRun

Digest = Annotated[str, Field(strict=True, pattern="^[0-9a-f]{64}$")]


class PanelMember(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor_id: UUID
    person_hash: Digest
    qualification_hash: Digest


class AssignedPanel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reviewers: list[PanelMember] = Field(min_length=2, max_length=2)
    adjudicator: PanelMember
    expires_at: AwareDatetime

    @field_validator("expires_at", mode="before")
    @classmethod
    def explicit_timezone(cls, value):
        # AwareDatetime also accepts numeric epochs, which carry no explicit zone.
        if isinstance(value, str):
            return datetime.fromisoformat(value)
        if not isinstance(value, datetime):
            raise ValueError("Provide an expiry with an explicit timezone.")
        return value

    @model_validator(mode="after")
    def distinct_seats(self) -> Self:
        seats = [*self.reviewers, self.adjudicator]
        for field in ("actor_id", "person_hash", "qualification_hash"):
            if len({getattr(seat, field) for seat in seats}) != 3:
                raise ValueError("Each seat requires a distinct actor, person and qualification.")
        return self

    def permits(self, actor: UUID, stage: str) -> bool:
        if stage == "REVIEW":
            return any(actor == seat.actor_id for seat in self.reviewers)
        return stage == "RESOLVE" and actor == self.adjudicator.actor_id


def _now() -> datetime:
    return datetime.now(UTC)


def assignment_fields(panel: AssignedPanel, creator: UUID) -> dict:
    issued = _now()
    if panel.expires_at <= issued or any(
        seat.actor_id == creator for seat in [*panel.reviewers, panel.adjudicator]
    ):
        raise ValueError("Invalid appointment.")
    return {
        "assigned_panel": panel.model_dump(mode="json"),
        "assigned_at": issued.isoformat(),
        "ballot_receipts": {},
    }


def _panel(data: dict) -> AssignedPanel:
    panel = AssignedPanel.model_validate(data["assigned_panel"])
    creator = UUID(data["creator"])
    if any(s.actor_id == creator for s in [*panel.reviewers, panel.adjudicator]):
        raise ValueError("Invalid panel creator.")
    return panel


def eligible(data: dict, actor: UUID, stage: str) -> bool:
    try:
        panel = _panel(data)
        return (
            panel.permits(actor, stage)
            and datetime.fromisoformat(data["assigned_at"]) <= _now() < panel.expires_at
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def with_receipt(data: dict, actor: UUID, stage: str, packet_id: str, labels: dict) -> dict:
    """Return a copy so a failed submission cannot leave a receipt on the ORM row."""
    panel = _panel(data)
    now = _now()
    receipts = data["ballot_receipts"]
    if (
        not panel.permits(actor, stage)
        or not datetime.fromisoformat(data["assigned_at"]) <= now < panel.expires_at
        or str(actor) in receipts
    ):
        raise ValueError("Invalid ballot.")
    receipt = {
        "stage": stage,
        "submitted_at": now.isoformat(),
        "packet_id": packet_id,
        "labels_hash": canonical_json_hash(labels),
    }
    return {**data, "ballot_receipts": {**receipts, str(actor): receipt}}


def validate_assignment(run: JudgeCalibrationRun) -> bool:
    """Check frozen declaration and ballot evidence at submission time, not current time.

    Ordinary reports have no assignment evidence. Membership is checked by the API.
    """
    try:
        return _validate_frozen(run)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError):
        return False


def _validate_frozen(run: JudgeCalibrationRun) -> bool:
    from packages.evaluation.calibration.ballots import _render
    from packages.evaluation.calibration.reviews import METHOD, Sample, conflicts, report_hash

    if (
        run.method_version != METHOD
        or run.status not in {"CALIBRATED", "REJECTED"}
        or not run.report_hash
        or run.report_hash != report_hash(run)
    ):
        return False
    data = run.review_set
    panel = _panel(data)
    issued = datetime.fromisoformat(data["assigned_at"])
    reviews, receipts = data["reviews"], data["ballot_receipts"]
    reviewers = {str(s.actor_id) for s in panel.reviewers}
    resolver = str(panel.adjudicator.actor_id)
    if (
        set(reviews) != reviewers
        or data["adjudicator"] != resolver
        or set(receipts) != reviewers | {resolver}
    ):
        return False
    rows, families = data["samples"], data["families"]
    keys = {s["key"] for s in rows}
    if (
        len(keys) != len(rows)
        or not 2 <= len(keys) <= 500
        or set(families) != keys
        or any(not re.fullmatch("[0-9a-f]{32}", key) or not families[key] for key in keys)
        or any(set(labels) != keys for labels in reviews.values())
    ):
        return False
    samples = [Sample(**s, family_id=families[s["key"]]) for s in rows]
    if (
        any(not s.reference or s.family_id != families[s.key] for s in samples)
        or canonical_json_hash([s.model_dump() for s in samples]) != run.dataset_hash
    ):
        return False
    disputed = set(conflicts(data))
    resolved = data["resolutions"]
    if (
        set(resolved) != disputed
        or data["gold"] != {**next(iter(reviews.values())), **resolved}
        or canonical_json_hash(data["gold"]) != run.human_labels_version
    ):
        return False
    deadline = datetime.fromisoformat(receipts[resolver]["submitted_at"])
    for actor, labels in {**reviews, resolver: resolved}.items():
        stage = "RESOLVE" if actor == resolver else "REVIEW"
        evidence = receipts[actor]
        submitted = datetime.fromisoformat(evidence["submitted_at"])
        original, _ = _render(run, UUID(actor), stage, disputed if actor == resolver else keys)
        if (
            not issued <= submitted <= deadline < panel.expires_at
            or any(v not in ("PASS", "REJECT") for v in labels.values())
            or evidence["stage"] != stage
            or evidence["packet_id"] != original["packet_id"]
            or evidence["labels_hash"] != canonical_json_hash(labels)
        ):
            return False
    return True
