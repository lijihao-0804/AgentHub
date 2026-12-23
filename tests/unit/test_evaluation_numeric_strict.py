"""Exercise numeric scorer identity, dispatch and reduction through frozen profiles."""

from decimal import localcontext
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.scoring.case_profile import evaluate_profile_case
from packages.evaluation.scoring.identity import verify_profile_identity
from packages.evaluation.scoring.models import EvaluationProfileVersion
from packages.evaluation.scoring.registry import (
    is_scorer_available,
    legacy_profile_config_hash,
    profile_config_hash,
    validate_profile_config,
)


def profile(version):
    spec = {"id": "n", "type": "NUMERIC_TOLERANCE", "role": "REQUIRED"}
    if version is not None:
        spec["version"] = version
    return {"scorers": [spec]}


def score(expected, observed, *, unit=None, version="v2"):
    config = validate_profile_config(profile(version))
    return evaluate_profile_case(
        SimpleNamespace(expected=expected),
        {"numeric_value": observed, "numeric_unit": unit},
        config,
    )


@pytest.mark.parametrize("version", [None, "v1"])
def test_frozen_v1_identity_and_behavior(version):
    assert profile_config_hash(profile(version)) == (
        "c9c2667405b3dd5a7b9e7ee8017a425a6e6983a766c4e4fe373ddb2b1786ba94"
    )
    assert legacy_profile_config_hash(profile(version)) == (
        "66765c7ae2612763d78b492ce668ecd33bcc6e1154213b848ddf52adfc726f1d"
    )
    for expected, observed in (
        ({"value": "9007199254740993"}, "9007199254740992"),
        ({"value": "1 m", "unit": "kg"}, "1 m"),
        ({"value": "1 ms"}, "1 Ms"),
    ):
        result = score(expected, observed, version=version)
        assert result.status == "PASS"
        assert result.outcomes["n"].scorer_implementation == "numeric-tolerance-v1"


def test_v2_is_opt_in_and_bound_to_its_own_implementation():
    assert is_scorer_available("NUMERIC_TOLERANCE", "v2")
    assert profile_config_hash(profile("v2")) != profile_config_hash(profile("v1"))
    item = SimpleNamespace(expected={"value": 9007199254740993})
    obs = {"numeric_value": 9007199254740992}
    v1 = evaluate_profile_case(item, obs, profile(None)).outcomes["n"]
    v2 = evaluate_profile_case(item, obs, profile("v2")).outcomes["n"]
    assert (v1.status, v2.status) == ("PASS", "FAIL")
    assert v2.scorer_version == "v2" and v2.scorer_implementation == "numeric-tolerance-v2"
    assert v2.scorer_config_hash != v1.scorer_config_hash
    with pytest.raises(AgentHubError) as exc:
        validate_profile_config(profile("v3"))
    assert exc.value.code == "EVALUATION_SCORER_VERSION_UNSUPPORTED"


def test_published_profile_preserves_mixed_version_receipts():
    specs = [dict(profile(v)["scorers"][0], id=v) for v in ("v1", "v2")]
    config = validate_profile_config({"scorers": specs})
    version = EvaluationProfileVersion(
        id=uuid4(), status="PUBLISHED", profile_hash=profile_config_hash(config), **config
    )
    identity = verify_profile_identity(version)
    result = evaluate_profile_case(
        SimpleNamespace(expected={"value": "9007199254740993"}),
        {"numeric_value": "9007199254740992"},
        identity.config,
    )
    assert result.status == "FAIL"
    assert result.outcomes["v1"].status == "PASS" and result.outcomes["v2"].status == "FAIL"
    for scorer in identity.scorers:
        assert result.outcomes[scorer.id].scorer_config_hash == scorer.config_hash
        assert result.outcomes[scorer.id].scorer_implementation == scorer.implementation


@pytest.mark.parametrize(
    "expected,observed,unit",
    [
        ({"answer": "1 km", "unit": "km"}, "1000 m", "m"),
        ({"value": 1, "unit": "kg"}, 1000, "g"),
        ({"value": "1 s"}, "1000 ms", None),
        ({"value": "0.01 m"}, "10 mm", None),
        ({"value": 0.5, "unit": "cm"}, ".005 m", None),
        ({"value": "50%", "unit": "%"}, "50%", "%"),
        ({"value": "2 USD", "unit": "usd"}, "2 usd", "USD"),
        ({"value": "9007199254740993 km"}, "9007199254740993000 m", None),
        ({"value": "1 km", "abs_tol": "0.001"}, "1000001 mm", None),
        ({"value": "-20", "rel_tol": 0.05}, "-21", None),
        ({"value": 0, "abs_tol": "1e-12", "rel_tol": 0.9}, "-.000000000001", None),
        ({"value": 1, "rel_tol": "0.1", "abs_tol": "0.01"}, "1.1", None),
    ],
)
def test_exact_conversion_and_inclusive_boundaries(expected, observed, unit):
    with localcontext() as ctx:
        ctx.prec = 2
        assert score(expected, observed, unit=unit).status == "PASS"


@pytest.mark.parametrize(
    "expected,observed,unit",
    [
        ({"value": "9007199254740993"}, "9007199254740992", None),
        ({"value": "9007199254740993 km"}, "9007199254740992999 m", None),
        ({"value": "1 m"}, "1 m", "kg"),
        ({"value": "1 m"}, "1 m", "km"),
        ({"value": "1 m"}, "1 M", None),
        ({"value": "1 ms"}, "1 Ms", None),
        ({"value": "1 mm"}, "1 Mm", None),
        ({"value": "1 kg"}, "1", "KG"),
        ({"value": "1 usd"}, "1 UsD", None),
        ({"value": "1 kg", "abs_tol": 10000}, "1 km", None),
        ({"value": "50%"}, "50", None),
        ({"value": "1 s"}, "1 m", None),
        ({"value": "1 km", "abs_tol": "0.00099999999999999999999"}, "1000001 mm", None),
        ({"value": 1, "rel_tol": "0.1"}, "1.10000000000000000000000000001", None),
        ({"value": 0, "rel_tol": 1}, "1e-300", None),
        ({"value": 1}, "1\n1", None),
        ({"value": 1}, "1", False),
        ({"value": 1}, True, None),
    ],
)
def test_strict_mismatch(expected, observed, unit):
    with localcontext() as ctx:
        ctx.prec = 2
        result = score(expected, observed, unit=unit)
    assert result.status == "FAIL" and result.outcomes["n"].value == 0


@pytest.mark.parametrize(
    "expected",
    [
        {"value": "1 m", "unit": "kg"},
        {"answer": "1 m", "unit": "km"},
        {"value": "1 M"},
        {"value": 1, "unit": "MS"},
        {"value": 1, "unit": ["m"]},
        {"value": 1, "abs_tol": True},
        {"value": 1, "abs_tol": "1 m"},
        {"value": 1, "rel_tol": "-1e-300"},
        {"value": 1, "abs_tol": "1e1000000"},
        {"value": 1, "rel_tol": float("inf")},
    ],
)
def test_invalid_reference_cannot_pass_or_blame_the_answer(expected):
    result = score(expected, "1 m")
    assert result.status == "INCONCLUSIVE"
    assert result.outcomes["n"].status == "NOT_AVAILABLE"


@pytest.mark.parametrize(
    "value",
    ["9" * 129, "1e-1000000", 10**5000, float(2**53), float("nan"), "NaN", "Infinity"],
    ids=["long", "exponent", "integer", "unsafe-float", "nan", "nan-text", "infinity"],
)
def test_out_of_bounds_before_conversion(value):
    assert score({"value": value}, value).status == "INCONCLUSIVE"
    assert score({"value": 0}, value).status == "FAIL"


def test_missing_observation_remains_unknown():
    result = score({"value": 1}, None)
    assert result.status == "INCONCLUSIVE" and result.outcomes["n"].status == "UNKNOWN"
