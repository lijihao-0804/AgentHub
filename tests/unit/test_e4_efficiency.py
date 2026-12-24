"""Pre-publication checks with in-memory fixtures only."""

from copy import deepcopy

import pytest

from scripts.eval4_experiment import _check_reviewed_version, _items
from scripts.eval4_runtime import EFFICIENT, REVIEWED, method_config, prepare_cases
from tests.unit.test_e4_binding import _version
from tests.unit.test_e4_reference_audit import _batch


def test_reference_and_challenger_differ_in_instructions_only():
    reference = method_config(REVIEWED)
    comparison = method_config(EFFICIENT)
    assert comparison["prompts"]["baseline"] == reference["prompts"]["candidate"]
    assert comparison["prompts"]["candidate"] != comparison["prompts"]["baseline"]
    assert set(comparison["modes"].values()) == {"low"}
    for key in ("model", "max_tokens", "temperature", "retry_attempts"):
        assert comparison[key] == reference[key]
    for arm, prompt in comparison["prompts"].items():
        spec = deepcopy(_version("candidate").resolved_spec)
        spec["prompt"]["system_prompt"] = prompt
        _check_reviewed_version(arm, spec, EFFICIENT)
        with pytest.raises(ValueError):
            _check_reviewed_version(arm, spec, REVIEWED)
        spec["model"]["capabilities"]["reasoning_mode"] = "off"
        with pytest.raises(ValueError):
            _check_reviewed_version(arm, spec, EFFICIENT)


def test_efficiency_binding_cannot_downgrade_or_reuse_review():
    plan, refs, reviews = _batch()
    with pytest.raises(ValueError, match="independent"):
        prepare_cases(plan, refs, method=EFFICIENT)
    rows, digest = prepare_cases(plan, refs, method=EFFICIENT, independent=reviews)
    old_rows, old = prepare_cases(plan, refs, method=REVIEWED, independent=reviews)
    assert old != digest
    published = _items(rows, "HOLDOUT", method_hash=digest)
    assert published == _items(old_rows, "HOLDOUT", method_hash=old)
    assert published[0]["input"] == {"question": plan[0]["prompt"]}
    for replacement in [
        dict(reviewed_version=REVIEWED),
        dict(reviewed_version="other"),
        dict(reviewed_method=old),
    ]:
        with pytest.raises(ValueError):
            _items([{**rows[0], **replacement}], "HOLDOUT", method_hash=digest)
    for key in ("reviewed_version", "reviewed_manifest", "reviewed_split", "reviewed_method"):
        changed = deepcopy(rows)
        changed[0].pop(key)
        with pytest.raises(ValueError):
            _items(changed, "HOLDOUT", method_hash=digest)
    stripped = [{k: v for k, v in rows[0].items() if not k.startswith("reviewed_")}]
    with pytest.raises(ValueError, match="manifest"):
        _items(stripped, "HOLDOUT", method_hash=digest)
    stripped[0]["domain"] = "unknown"
    with pytest.raises(ValueError, match="domain"):
        _items(stripped, "DEV", method_hash=digest)
    reviews[0]["ambiguous"] = True
    with pytest.raises(ValueError, match="independent"):
        prepare_cases(plan, refs, method=EFFICIENT, independent=reviews)
