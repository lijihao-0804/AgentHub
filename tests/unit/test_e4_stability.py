"""Only tiny synthetic fixtures. Never read a held-out problem or contact a provider."""

from copy import deepcopy

import pytest

from packages.evaluation.cross_domain import EXPANDED_EVIDENCE_DOMAINS
from scripts import eval4_runtime as runtime
from scripts.eval4_experiment import _check_reviewed_version, _items
from tests.unit.test_e4_binding import _version
from tests.unit.test_e4_reference_audit import _batch


def _balanced():
    tasks, gold, reviews = [], [], []
    for domain in EXPANDED_EVIDENCE_DOMAINS:
        for split in ("base", "transfer"):
            for permit in (False, True):
                (t,), (g,), (b,) = _batch()
                key = f"local-{len(tasks)}"
                t.update(
                    id=key, family_id=key, domain=domain, split=split, prompt=t["prompt"] + key
                )
                g["id"] = b["id"] = key
                if permit:
                    for row in (b, g):
                        row["expected"].update(decision="answer", status="甲", conclusion="可")
                    g["forbidden_decisions"] = ["refuse"]
                tasks.append(t)
                gold.append(g)
                reviews.append(b)
    return tasks, gold, reviews


def _freeze(triple):
    tasks, gold, reviews = triple
    return runtime.prepare_cases(tasks, gold, method=runtime.STABLE, independent=reviews)


def test_proof_challenger_needs_all_independently_confirmed_alternatives():
    tasks, gold, reviews = _balanced()
    with pytest.raises(ValueError, match="alternative proof"):
        runtime.prepare_cases(tasks, gold, independent=reviews, method=runtime.COVERAGE)
    for review in reviews:
        review["evidence_sets"].append(["E1"])
    rows, digest = runtime.prepare_cases(tasks, gold, independent=reviews, method=runtime.COVERAGE)
    stable = _freeze((tasks, gold, reviews))[1]
    assert digest != stable
    assert len(_items(rows, "HOLDOUT", method_hash=digest)) == 32
    with pytest.raises(ValueError):
        _items(rows, "HOLDOUT", method_hash=stable)
    with pytest.raises(ValueError):
        runtime.prepare_cases(
            tasks[:-1], gold[:-1], independent=reviews[:-1], method=runtime.COVERAGE
        )
    with pytest.raises(ValueError):
        runtime.prepare_cases(tasks, gold, method=runtime.COVERAGE)


def test_stability_freezes_arms_permutation_budget_and_published_rows(monkeypatch):
    panel = _balanced()
    items, digest = _freeze(panel)
    published = _items(items, "HOLDOUT", method_hash=digest)
    assert len(items) == len(published) == 32
    assert all(r["reviewed_version"] == runtime.STABLE for r in items)
    assert all(
        row["input"] == {"question": t["prompt"]}
        for row, t in zip(published, panel[0], strict=True)
    )
    assert runtime.stability_budget(development=False) == {
        "case_timeout_seconds": 120,
        "case_order": "paired-waves-v1",
        "holdout_max_exposures": 1,
        "max_concurrency": 4,
    }
    assert "holdout_max_exposures" not in runtime.stability_budget(development=True)
    order = runtime.order_slots
    monkeypatch.setattr(runtime, "order_slots", lambda n: order(n)[::-1])
    assert _freeze(panel)[1] != digest
    monkeypatch.setattr(runtime, "order_slots", order)
    monkeypatch.setattr(runtime, "stability_budget", lambda **kw: {"max_concurrency": 3})
    assert _freeze(panel)[1] != digest


@pytest.mark.parametrize("missing", [1, 4, 8])
def test_stability_rejects_partial_or_unbalanced_holdout_before_dispatch(missing):
    with pytest.raises(ValueError, match="strata"):
        _freeze([x[:-missing] for x in _balanced()])


def test_stability_requires_scoped_refusals_and_independent_review():
    tasks, gold, reviews = _balanced()
    with pytest.raises(ValueError, match="independent"):
        runtime.prepare_cases(tasks, gold, method=runtime.STABLE)
    gold[0]["forbidden_decisions"] = []
    with pytest.raises(ValueError, match="strata"):
        _freeze((tasks, gold, reviews))


def test_new_domains_require_the_new_method_and_keep_development_separate():
    tasks, gold, _ = _balanced()
    tasks, gold = tasks[-1:], gold[-1:]
    rows, digest = runtime.prepare_cases(tasks, gold, method=runtime.STABLE, development=True)
    assert len(_items(rows, "DEV", method_hash=digest)) == 1
    with pytest.raises(ValueError, match="changed"):
        _items(rows, "HOLDOUT", method_hash=digest)
    for name in (runtime.METHOD, runtime.REVIEWED, runtime.EFFICIENT):
        with pytest.raises(ValueError, match="slice"):
            runtime.prepare_cases(tasks, gold, method=name, development=True)
    old = [{k: v for k, v in rows[0].items() if not k.startswith("reviewed_")}]
    with pytest.raises(ValueError, match="domain"):
        _items(old, "DEV", method_hash=digest)


@pytest.mark.parametrize("arm", ["baseline", "candidate"])
def test_stability_is_prompt_only_at_equal_inference_settings(arm):
    current = runtime.method_config(runtime.STABLE)
    previous = runtime.method_config(runtime.EFFICIENT)
    assert current["prompts"]["baseline"] == previous["prompts"]["baseline"]
    assert current["prompts"]["candidate"] not in previous["prompts"].values()
    assert "domains" not in previous and "provider_timeout_seconds" not in previous
    spec = deepcopy(_version(arm).resolved_spec)
    spec["prompt"]["system_prompt"] = current["prompts"][arm]
    spec["model"]["timeout_seconds"] = 110.0
    spec["model"]["capabilities"].update(
        reasoning_mode="low",
        max_context_tokens=8192,
        streaming=False,
        max_output_tokens=3072,
        explicit_prompt_cache=False,
    )
    _check_reviewed_version(arm, spec, runtime.STABLE)
    for name, changed in [
        ("streaming", True),
        ("reasoning_mode", "off"),
        ("max_context_tokens", 32768),
        ("max_output_tokens", 1024),
        ("gateway_adapter", "other"),
        ("explicit_prompt_cache", True),
        ("timeout_seconds", 90),
    ]:
        bad = deepcopy(spec)
        target = bad["model"] if name == "timeout_seconds" else bad["model"]["capabilities"]
        target[name] = changed
        with pytest.raises(ValueError, match="does not match"):
            _check_reviewed_version(arm, bad, runtime.STABLE)
