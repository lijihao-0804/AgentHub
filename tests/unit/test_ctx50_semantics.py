from dataclasses import replace

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx50_calibration import Twin, calibrate, validate
from scripts.ctx50_semantics import Signals, observe


def context():
    subject = "Z10"
    items = [
        dict(
            workspace="one",
            actor="self",
            id=f"e{i}",
            version=1,
            object_id=subject,
            state="issued",
            effective=1,
            slot=k,
            value=v,
            text=f"经核定，{subject}的{k}为{v}。",
        )
        for i, (k, v) in enumerate((("班车", "春风"), ("车位", "七号")), 1)
    ]
    return dict(
        scope=Scope("one", "self", "o", "t", "v", b"test"),
        target=subject,
        turn=3,
        records=items,
        visible=["e1", "e2"],
        revoked=(),
        routes=[["班车", "车位"]],
        check_access=lambda: True,
    )


def confident(pairs):
    assert len(pairs) == 4
    return [[0.96, 0.01, 0.03], [0.02, 0.01, 0.97]] * 2


def test_positive_thresholds_and_direction():
    result = observe(local_score=confident, **context())
    assert result == Signals(*([(True, True)] * 4))
    result = observe(
        local_score=lambda p: [
            [0.81, 0.18, 0.01],
            [0.1, 0.1, 0.8],
            [0.98, 0, 0.02],
            [0.7, 0.2, 0.1],
        ],
        **context(),
    )
    assert result == Signals((True, True), (True, False), (True, False), (False, False))


@pytest.mark.parametrize(
    "text",
    [
        "Z10 的车位暂定为七号。",
        "此前 Z10 的车位为七号。",
        "Z10 的车位为七号至九号。",
        "Z10 的车位为七号楼。",
        "Z10 的车位待定，Z11 的车位为七号。",
        "Z10 的车位借用 Z11，填七号。",
        "若获批，Z10 的车位为七号。",
        "Z10 的车位并非七号。",
        "Z10 的车位为七号，记录已撤销。",
    ],
)
def test_guard_vetoes_overconfident_model(text):
    cfg = context()
    cfg["records"][1]["text"] = text
    res = observe(local_score=confident, **cfg)
    assert res.contrast == (True, True)
    assert res.bounded == res.strict == (True, False)


@pytest.mark.parametrize(
    "fault", ["actor", "workspace", "object_id", "denied", "hidden", "revoked", "prefix"]
)
def test_denied_projection_never_dispatched(fault):
    c = context()
    if fault == "denied":
        c["check_access"] = lambda: False
    elif fault == "hidden":
        c["visible"] = ["e1"]
    elif fault == "revoked":
        c["revoked"] = ["e1"]
    elif fault == "prefix":
        c["records"][0]["text"] = "Z100 的班车为春风。"
    else:
        c["records"][0][fault] = "other"
    assert observe(local_score=lambda _: pytest.fail("forbidden"), **c) is None


def test_change_during_scoring_and_bad_outputs():
    for fault in ("version", "grant", "text"):
        c = context()
        enabled = [True]
        c["check_access"] = lambda enabled=enabled: enabled[0]

        def change(p, fault=fault, c=c, enabled=enabled):
            if fault == "grant":
                enabled[0] = False
            elif fault == "version":
                c["records"][0][fault] += 1
            else:
                c["records"][0][fault] += "勘误"
            return confident(p)

        assert observe(local_score=change, **c) is None
    for bad in ([[1, 1, 0]] * 4, [], [[1.0, 0, float("nan")]] * 4):
        with pytest.raises(ValueError):
            observe(local_score=lambda p, bad=bad: bad, **context())


def sample(prefix, n=96):
    valid = Signals(*([(True, True)] * 4))
    invalid = Signals((True, True), (True, True), (False, True), (False, True))
    return [
        Twin(f"{prefix}d{i // 6}", f"{prefix}f{i}", f"{prefix}o{i}", 0, valid, invalid)
        for i in range(n)
    ]


def test_one_bad_field_blocks_calibration_even_when_other_field_already_rejected():
    c = sample("a")
    assert calibrate(c)["selection"] == "strict"
    assert calibrate(c[:60])["selection"] == "abstain"
    c[0] = replace(c[0], invalid=Signals(*([(True, False)] * 4)))
    r = calibrate(c)
    assert r["selection"] == "abstain"
    assert r["calibration"]["strict"]["bad_compositions"] == 0
    assert r["calibration"]["strict"]["bad_fields"] == 1
    assert validate(c, sample("b"), selected="abstain")["risk_supported"] is False


def test_heldout_cannot_tune_choice_or_reuse_domain():
    c = sample("a")
    h = sample("b")
    r = validate(c, h, selected="strict")
    assert r["risk_supported"] and r["locked"]["domain_upper"] > 0.05
    with pytest.raises(ValueError):
        validate(c, h, selected="bounded")
    for k in ("domain", "family", "subject"):
        bad = replace(h[0], **{k: getattr(c[0], k)})
        with pytest.raises(ValueError):
            validate(c, [bad, *h[1:]], selected="strict")
    h[0] = replace(h[0], valid=None)
    assert validate(c, h, selected="strict")["locked"]["missed"] == 1
    with pytest.raises(ValueError):
        calibrate([c[0], *c])
    with pytest.raises(ValueError):
        calibrate([replace(c[0], changed=False)])
    with pytest.raises(ValueError):
        calibrate([replace(c[0], invalid=Signals((False, False), *([(True, True)] * 3)))])
