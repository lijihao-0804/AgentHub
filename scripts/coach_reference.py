"""Pair the private pre-V1 smoke sample with a candidate for a fresh blind review.

This is an operator-assisted development comparison. It does not grant holdout
exposure or turn an historical sample into a randomized experiment.
"""

from uuid import UUID

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.blind_review import Plan
from scripts.coach_blind import freeze
from scripts.coach_teaching import cases, evaluate

REFERENCE = {
    "build": "6770b6bf7138190b2afb9f056bc2e77636455150",
    "site_build": "e96ab097f6f107b65d77ce10a34a8b16db617427",
    "release": "29754e6a-72d4-44ce-afb1-b4f81ee7c5e0",
    "spec": "6f709be0e0632e9cf3a8d3b4355abb541f527be019b55d1d1bd6620a6db94f15",
    "model": "deepseek-flash",
    "development": "deefa7e0a784103084eeccf8019d11ae691add278c1e8ae3780ddab629f381a6",
    "observed": "dcb1590ffc2b10f048d6ffa1932e8962e7202aa5d07eabd6e69a592c0af42c69",
    "prior_plan": "cc0282dbfc0057dc05fe1ad4b989108d068c6f2d88fe9196f01229a08d797975",
}


def paired_sample(reference: dict, candidate: dict, candidate_version: UUID) -> dict:
    """Regrade both arms. Never trust cached gates or transfer the old reviewers' votes."""
    if canonical_json_hash(cases("dev")) != REFERENCE["development"]:
        raise ValueError("Development prompts changed. Collect a new baseline.")
    if canonical_json_hash(reference) != REFERENCE["observed"]:
        raise ValueError("Reference evidence changed.")
    for arm in (reference, candidate):
        if (
            not isinstance(arm, dict)
            or arm.get("split") != "dev"
            or evaluate(arm)["decision"] != "needs_blind_review"
            or len(arm["variants"]) != 1
        ):
            raise ValueError("Expected one observed development sample per arm.")
    old, new = reference["variants"][0], candidate["variants"][0]
    if (
        old["release"] != REFERENCE["release"]
        or not candidate_version.int
        or new["release"] != str(candidate_version)
    ):
        raise ValueError("Release mismatch.")
    # A code-only release may keep the same immutable model version.
    # Add an arm label only after verifying the observed release on each row.
    variants = []
    for name, arm in (("reference", old), ("candidate", new)):
        label = f"{name}/{arm['release']}"
        turns = [dict(row, release=label) for row in arm["turns"]]
        variants.append(dict(arm, release=label, turns=turns))
    paired = {"schema_version": 1, "source": "observed", "split": "dev", "variants": variants}
    if evaluate(paired)["decision"] != "needs_blind_review":
        raise ValueError("Arms must have independent runs and conversations.")
    return paired


def prepare(
    reference: dict,
    candidate: dict,
    candidate_version: UUID,
    *,
    submitter: UUID,
    reviewers: tuple[UUID, UUID],
    adjudicator: UUID,
) -> tuple[dict, Plan]:
    paired = paired_sample(reference, candidate, candidate_version)
    plan = freeze(paired, submitter=submitter, reviewers=reviewers, adjudicator=adjudicator)
    return paired, plan
