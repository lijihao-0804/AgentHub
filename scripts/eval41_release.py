"""Freeze a reviewable method before native publication. No API or spend permission."""

from dataclasses import dataclass
from re import fullmatch

from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.evaluation.datasets import validate_dataset_items
from packages.evaluation.environments.trial_verdict import VERSION
from scripts.eval41_case_preflight import preflight_cases
from scripts.eval41_trials import DECISION_PROTOCOL, PROTOCOL, trial_item
from scripts.eval42_decision import SCOPED_PROTOCOL


def _baseline(candidate: str) -> str:
    return DECISION_PROTOCOL if candidate == SCOPED_PROTOCOL else PROTOCOL


@dataclass(frozen=True, slots=True)
class ReviewedTrial:
    split: str
    repetitions: int
    build_sha: str
    prompt_by_arm: dict[str, str]
    expected_rows_hash: str
    review_hash: str
    method_hash: str

    def verify_rows(self, rows) -> None:
        if (
            self.split not in ("DEV", "HOLDOUT")
            or type(self.repetitions) is not int
            or self.repetitions != (3 if self.split == "HOLDOUT" else 1)
            or set(self.prompt_by_arm) != {"baseline", "candidate"}
            or self.prompt_by_arm["baseline"] != _baseline(self.prompt_by_arm["candidate"])
            or (
                self.prompt_by_arm["candidate"] not in (DECISION_PROTOCOL, SCOPED_PROTOCOL)
                and not self.prompt_by_arm["candidate"].startswith(PROTOCOL)
            )
            or self.prompt_by_arm["candidate"] == PROTOCOL
            or not fullmatch("[0-9a-f]{40}", self.build_sha)
            or not fullmatch("[0-9a-f]{64}", self.review_hash)
            or not rows
            or any(r["split"] != self.split for r in rows)
            or self.expected_rows_hash != digest(rows)
            or self.method_hash != _method(self)
        ):
            raise ValueError("Trial manifest mismatch")


def _method(review):
    return digest(
        dict(
            version=VERSION,
            prompts=review.prompt_by_arm,
            build=review.build_sha,
            rows=review.expected_rows_hash,
            review=review.review_hash,
            repetitions=review.repetitions,
            split=review.split,
            temperature=0,
            reasoning="off",
            max_output=512,
            attempts_per_turn=1,
        )
    )


def prepare_review(
    cases, *, candidate: str, build_sha: str, split: str, previous=(), selected=None, attested=None
) -> tuple[ReviewedTrial, list[dict]]:
    """Only DEV may select a subset, after validating the full control design.

    The local operator must supply the adjudicated blind-review manifest for
    HOLDOUT. A digest binds evidence, it does not authenticate a human.
    """
    from dataclasses import replace

    checks = preflight_cases(cases, previous=previous)
    approval_key = digest({"cases": cases, "previous": previous, "checks": checks})
    if split == "HOLDOUT":
        if (
            not previous
            or selected is not None
            or type(attested) is not dict
            or attested.get("subject") != approval_key
            or attested.get("accepted") is not True
            or attested.get("unresolved") != 0
            or set(checks["domains"]) != {"education", "research", "refund"}
            or not isinstance(attested.get("ballots"), dict)
            or set(attested["ballots"]) != set(checks["domains"])
            or len(set(attested["ballots"].values())) != 3
            or not all(
                type(v) is str and fullmatch("[0-9a-f]{64}", v)
                for v in attested["ballots"].values()
            )
        ):
            raise ValueError("Incomplete independent review")
    if selected is not None:
        if (
            not selected
            or any(type(i) is not int or not 0 <= i < len(cases) for i in selected)
            or len(set(selected)) != len(selected)
        ):
            raise ValueError("Bad DEV selection")
        cases = [cases[i] for i in selected]
    rows = validate_dataset_items(
        [trial_item(c, ordinal=i, split=split) for i, c in enumerate(cases)]
    )
    reviewed = ReviewedTrial(
        split,
        3 if split == "HOLDOUT" else 1,
        build_sha,
        {"baseline": _baseline(candidate), "candidate": candidate},
        digest(rows),
        digest({"preflight": approval_key, "receipt": attested}),
        "",
    )
    reviewed = replace(reviewed, method_hash=_method(reviewed))
    reviewed.verify_rows(rows)
    return reviewed, rows
