import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx49_inference import Signal, audit


@pytest.fixture
def sample():
    rows = [
        dict(
            workspace="one",
            actor="self",
            object_id="车间",
            id=f"e{i}",
            slot=k,
            value=v,
            text=f"车间的{k}为{v}。",
            version=1,
            state="issued",
            effective=1,
        )
        for i, (k, v) in enumerate((("组别", "丁组"), ("工序", "检验")), 1)
    ]
    return dict(
        scope=Scope("one", "self", "team", "thread", "trial", b"secret"),
        target="车间",
        turn=4,
        records=rows,
        routes=[["组别", "工序"]],
        visible=["e1", "e2"],
        revoked=(),
        check_access=lambda: True,
    )


def good(pairs):
    return [[0.8, 0.1, 0.1], [0.1, 0.1, 0.8]] * (len(pairs) // 2)


def test_only_projected_premise_and_aligned_hypotheses(sample):
    def score(pairs):
        assert pairs == (
            ("车间的组别为丁组。", "车间的组别是丁组。"),
            ("车间的组别为丁组。", "车间的组别不是丁组。"),
            ("车间的工序为检验。", "车间的工序是检验。"),
            ("车间的工序为检验。", "车间的工序不是检验。"),
        )
        return [*good(pairs[:2]), [0.9, 0.1, 0], [0.2, 0.1, 0.7]]

    assert audit(**sample, local_score=score) == Signal((True, True), (True, False))
    assert audit(**sample, local_score=lambda p: [[0.5, 0.5, 0]] * 4) == Signal(
        (False, False), (False, False)
    )


@pytest.mark.parametrize(
    "key,value",
    [
        ("actor", "other"),
        ("object_id", "elsewhere"),
        ("workspace", "two"),
        ("text", "车间只记录了丁组。"),
        ("value", "戊组"),
        ("effective", 5),
        ("state", "revoked"),
    ],
)
def test_no_disclosure_for_invalid_field(sample, key, value):
    sample["records"][0][key] = value
    assert audit(**sample, local_score=lambda _: pytest.fail("not admitted")) is None


@pytest.mark.parametrize(
    "change", ["control", "revoke", "hidden", "access", "supersede", "duplicate"]
)
def test_fail_closed_before_scoring(sample, change):
    r = sample["records"][0]
    if change == "control":
        sample["routes"][0][0] = r["slot"] = "审批"
        r["text"] = "车间的审批为丁组。"
    elif change == "revoke":
        sample["revoked"] = ("e2",)
    elif change == "hidden":
        sample["visible"] = ["e1"]
    elif change == "access":
        sample["check_access"] = lambda: False
    else:
        sample["records"].append(dict(r, id="e3", version=1 if change == "duplicate" else 2))
    assert audit(**sample, local_score=lambda _: pytest.fail("not admitted")) is None


@pytest.mark.parametrize("change", ["text", "grant", "locator"])
def test_scope_or_premise_changed_during_scoring(sample, change):
    active = [True]
    sample["check_access"] = lambda: active[0]

    def scorer(pairs):
        if change == "text":
            sample["records"][0]["text"] = "车间的组别曾经为丁组。"
        elif change == "locator":
            sample["records"][0]["version"] += 1
        else:
            active[0] = False
        return good(pairs)

    assert audit(**sample, local_score=scorer) is None


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        [[1, 0, 0]],
        [[True, 0, 0]] * 4,
        [[1, 0.1, 0]] * 4,
        [[float("nan"), 0, 0]] * 4,
        [[-1, 1, 1]] * 4,
        [[0, 0, 1, 0]] * 4,
    ],
)
def test_bad_scores_are_not_silently_counted_as_negative(sample, bad):
    with pytest.raises(ValueError, match="inference"):
        audit(**sample, local_score=lambda _: bad)
