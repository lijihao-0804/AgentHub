import pytest

from scripts.ctx43_lineage import diagnose, scoped_ref

STAGES = ("authorized", "retrieved", "selected", "compressed", "delivered")
IDS = {
    "workspace": "space-private",
    "actor": "actor-private",
    "thread": "thread-private",
    "run": "run-private",
    "snapshot": "snapshot-private",
    "source": "source-private",
}
KEY = b"offline-fixture"


def test_scoped_ref_is_opaque_and_unambiguous():
    ref = scoped_ref(KEY, **IDS)
    assert ref == scoped_ref(KEY, **IDS)
    assert all(identifier not in ref for identifier in IDS.values())
    assert ref != scoped_ref(b"another-key", **IDS)
    left = {**IDS, "workspace": "甲|乙", "actor": "丙"}
    right = {**IDS, "workspace": "甲", "actor": "乙|丙"}
    assert scoped_ref(KEY, **left) != scoped_ref(KEY, **right)


@pytest.mark.parametrize("field", IDS)
def test_every_identifier_matters(field):
    changed = {**IDS, field: "another-id"}
    assert scoped_ref(KEY, **IDS) != scoped_ref(KEY, **changed)
    for missing in ("", " \t", None):
        with pytest.raises(ValueError):
            scoped_ref(KEY, **{**IDS, field: missing})


@pytest.mark.parametrize("key", [b"", b"  ", "not-bytes", None])
def test_reject_invalid_secret(key):
    with pytest.raises(ValueError):
        scoped_ref(key, **IDS)


@pytest.mark.parametrize("field", ["workspace", "actor", "thread", "run", "snapshot"])
def test_reject_splicing_scopes_even_when_all_expected_refs_are_present(field):
    original = scoped_ref(KEY, **IDS)
    other = scoped_ref(KEY, **{**IDS, field: "other", "source": "withdrawal"})
    stages = {stage: [original] for stage in STAGES}
    stages["compressed"].append(other)
    assert diagnose([[original]], stages, correct=True) == "compressed"
    with pytest.raises(ValueError):
        diagnose([[original, other]], stages, correct=True)


@pytest.mark.parametrize("stage", STAGES)
def test_first_loss_in_pipeline_order_including_missing_observations(stage):
    stages = {name: ["withdrawal", "approval"] for name in reversed(STAGES)}
    required = [["approval", "withdrawal"]]
    del stages[stage]
    assert diagnose(required, stages, correct=True) == stage
    stages[stage] = ["approval", "approval"]
    stages["delivered"] = []
    assert diagnose(required, stages, correct=False) == stage


def test_a_single_complete_alternative_must_survive_the_whole_path():
    required = [["a", "b"], ["a", "c"]]
    stages = {name: ["a", "b", "c"] for name in STAGES}
    stages["retrieved"] = ["c", "a", "extra"]
    assert diagnose(required, stages, correct=True) == "pass"
    assert diagnose(required, stages, correct=False) == "decision"
    stages["delivered"] = ["a", "b"]
    assert diagnose(required, stages, correct=True) == "delivered"
    stages["selected"] = ["b", "c"]
    assert diagnose(required, stages, correct=True) == "selected"


def test_last_request_cannot_borrow_an_earlier_delivery():
    approval = scoped_ref(KEY, **IDS)
    withdrawal = scoped_ref(KEY, **{**IDS, "source": "withdrawal"})
    required = [[approval, withdrawal]]
    stages = {stage: [approval, withdrawal] for stage in STAGES}
    assert diagnose(required, stages, correct=True) == "pass"
    stages["delivered"] = [approval]
    assert diagnose(required, stages, correct=True) == "delivered"
    with pytest.raises(ValueError):
        diagnose(required, {**stages, "delivered": [[approval], [withdrawal]]}, correct=True)


@pytest.mark.parametrize("required", [[], [[]], [["a"], []], [[" "]], ["a"], [["ctx43:v1:"]]])
def test_empty_or_malformed_alternatives_cannot_pass(required):
    with pytest.raises(ValueError):
        diagnose(required, {stage: ["a"] for stage in STAGES}, correct=True)


def test_truthy_decision_is_not_verification():
    with pytest.raises(ValueError):
        diagnose([["a"]], {stage: ["a"] for stage in STAGES}, correct="false")
