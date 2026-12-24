"""Only synthetic in-memory manifests and temporary, non-business artifacts."""

import hashlib
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.external import MILESTONES, REQUIRED, Delivery, summarize
from scripts.interviewforge_v3_receipts import convert


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _sample(root, channel="COACH", n=1, seen=None):
    nonce = str(uuid4())
    folder = root / nonce
    folder.mkdir()
    version, variant = str(uuid4()), str(uuid4())
    trials = [
        dict(
            case_execution_key=_digest(f"{nonce}-{i}"),
            case_key=_digest(f"synthetic-{i}"),
            agent_version_id=version,
            resolved_spec_hash=_digest(version),
            variant_id=variant,
            repetition_index=0,
        )
        for i in range(n)
    ]
    manifest = dict(
        schema="external-evaluation-v1",
        request_id=str(uuid4()),
        run_id=str(uuid4()),
        channel=channel,
        client_build="a" * 40,
        method_hash=_digest("method"),
        plan_hash=_digest(nonce),
        max_cost_cny="3",
        ttl_seconds=600,
        planned=n,
        trials=trials,
        trials_hash=canonical_json_hash(trials),
        required_checks=sorted(REQUIRED[channel]),
        status="RUNNING",
        expires_at="2030-01-01T00:00:00Z",
        exposure_index=1,
        git_commit="b" * 40,
        dataset_hash=_digest("dataset"),
        experiment_spec_hash=_digest("experiment"),
        experiment_id=str(uuid4()),
        dataset_id=str(uuid4()),
        dataset_version_id=str(uuid4()),
        paper_hash=_digest("synthetic"),
        rubric_hash=_digest("rubric"),
        pricing_snapshot_hash=_digest("pricing"),
    )
    requests, ah, site = [], [], []
    (folder / "ah.bin").write_bytes(nonce.encode())
    for i, trial in enumerate(trials):
        request = dict(
            plan_hash=manifest["plan_hash"],
            channel=channel,
            case_execution_key=trial["case_execution_key"],
            request_id=str(uuid4()),
            agent_version_id=version,
            resolved_spec_hash=trial["resolved_spec_hash"],
        )
        requests.append(request)
        link = dict(
            **request,
            execution_id=_digest(str(uuid4())),
            ah_artifact_hash=_digest(nonce),
            status="FINAL",
        )
        ah.append(dict(**link, ah_artifact_path=f"{nonce}/ah.bin"))
        text = f"if-{nonce}-{i}"
        (folder / str(i)).write_bytes(text.encode())
        site.append(
            dict(
                **link,
                evidence_path=f"{nonce}/{i}",
                evidence_hash=_digest(text),
                latency_ms=1200,
                first_text_ms=None if channel == "VOICE" else 0,
                render_ms=800 if channel == "INTERACTIVE_UI" else None,
                first_sound_ms=900 if channel == "VOICE" else None,
                cost_cny=None,
            )
        )
    return dict(
        manifest=manifest,
        requests=requests,
        ah=ah,
        site=site,
        evidence_root=root,
        grades=None,
        seen={} if seen is None else seen,
    )


def _grade(batch, receipt):
    row = next(
        r for r in batch["requests"] if r["case_execution_key"] == receipt.case_execution_key
    )
    return dict(
        case_execution_key=receipt.case_execution_key,
        channel=row["channel"],
        request_id=row["request_id"],
        evidence_hash=receipt.evidence_hash,
        checks=dict.fromkeys(REQUIRED[row["channel"]], "PASS"),
    )


@pytest.mark.parametrize(
    "channel,expected",
    [
        ("COACH", {"first_text_ms": 0}),
        ("INTERACTIVE_UI", {"first_text_ms": 0, "render_ms": 800}),
        ("VOICE", {"first_sound_ms": 900}),
    ],
)
def test_index_and_grade_preserve_timing_and_independent_verdict(tmp_path, channel, expected):
    batch = _sample(tmp_path, channel, n=2)
    batch["requests"].reverse()
    batch["ah"].reverse()
    batch["site"][1]["cost_cny"] = "0.00000001"
    index = convert(**batch)
    assert isinstance(index, Delivery)
    assert [r.case_execution_key for r in index.receipts] == [
        t["case_execution_key"] for t in batch["manifest"]["trials"]
    ]
    first, second = index.receipts
    assert first.milestones == expected and first.latency_ms == 1200
    assert first.cost_cny is None and second.cost_cny == "0.00000001"
    assert first.checks == {} and first.verdict(channel)[0] == "INCONCLUSIVE"
    assert first.evidence_hash != batch["site"][0]["evidence_hash"]
    batch["grades"] = [_grade(batch, second), _grade(batch, first)]
    batch["grades"][0]["checks"]["correctness"] = "FAIL"
    result = convert(**batch)
    assert result == Delivery.model_validate_json(result.model_dump_json()) == convert(**batch)
    passed, failed = result.receipts
    assert passed.evidence_hash == first.evidence_hash and passed.milestones == expected
    assert passed.verdict(channel)[0] == "PASS"
    assert failed.status == "FINAL" and failed.verdict(channel) == ("FAIL", "correctness")
    assert str(tmp_path) not in result.model_dump_json()
    assert batch["requests"][0]["request_id"] not in result.model_dump_json()


def test_no_fabricated_answer_or_empty_delivery(tmp_path):
    batch = _sample(tmp_path, n=6)
    batch["ah"].pop()
    batch["site"].pop()
    for i, status in enumerate(("NO_ANSWER", "ERROR", "CANCELLED", "UNKNOWN"), 1):
        batch["site"][i]["status"] = status
        if status != "NO_ANSWER":
            batch["ah"][i]["status"] = status
    receipts = convert(**batch).receipts
    assert len(receipts) == 5 and batch["manifest"]["planned"] == 6
    assert [r.verdict("COACH")[0] for r in receipts] == [
        "INCONCLUSIVE",
        "FAIL",
        "FAIL",
        "INCONCLUSIVE",
        "INCONCLUSIVE",
    ]
    batch["grades"] = [_grade(batch, receipts[1])]
    with pytest.raises(ValueError):
        convert(**batch)
    empty = _sample(tmp_path)
    empty.update(ah=[], site=[])
    assert convert(**empty) is None


def test_v3_aggregate_distinguishes_measured_zero_missing_and_total(tmp_path):
    batch = _sample(tmp_path, "INTERACTIVE_UI", n=2)
    batch["site"][1].update(first_text_ms=None, render_ms=None, latency_ms=None)
    rows = []
    for receipt in convert(**batch).receipts:
        row = receipt.model_dump(mode="json")
        row["verdict"] = receipt.verdict("INTERACTIVE_UI")[0]
        rows.append(row)
    summary = summarize(rows, milestones=MILESTONES["INTERACTIVE_UI"])
    assert summary["latency_count"] == 1 and summary["p50_ms"] == 1200
    assert summary["milestones"] == {
        "first_text_ms": {"count": 1, "p50_ms": 0, "p95_ms": 0},
        "render_ms": {"count": 1, "p50_ms": 800, "p95_ms": 800},
    }
    assert summary["unknown"] == 2 and summary["cost_cny"] is None


@pytest.mark.parametrize("field", ["request_id", "execution_id", "evidence_hash"])
def test_duplicates_in_one_batch(tmp_path, field):
    batch = _sample(tmp_path, n=2)
    for side in ("requests", "ah", "site"):
        left, right = batch[side]
        if field in left:
            right[field] = left[field]
    if field == "evidence_hash":
        batch["site"][1]["evidence_path"] = batch["site"][0]["evidence_path"]
    with pytest.raises(ValueError):
        convert(**batch)
    assert not batch["seen"]


def test_removal_of_previously_indexed_row_is_not_missing_evidence(tmp_path):
    original = _sample(tmp_path)
    convert(**original)
    original.update(ah=[], site=[])
    with pytest.raises(ValueError):
        convert(**original)


def test_reject_plan_request_reuse_and_contradictory_outcome(tmp_path):
    batch = _sample(tmp_path)
    for side in ("requests", "ah", "site"):
        batch[side][0]["request_id"] = batch["manifest"]["request_id"]
    with pytest.raises(ValueError):
        convert(**batch)
    batch = _sample(tmp_path)
    batch["ah"][0]["status"] = "UNKNOWN"
    with pytest.raises(ValueError):
        convert(**batch)


@pytest.mark.parametrize("field", ["channel", "request_id", "case_execution_key", "evidence_hash"])
def test_grade_cannot_be_transferred(tmp_path, field):
    batch = _sample(tmp_path)
    grade = _grade(batch, convert(**batch).receipts[0])
    grade[field] = {"channel": "VOICE", "request_id": str(uuid4())}.get(field, _digest("other"))
    with pytest.raises(ValueError):
        convert(**{**batch, "grades": [grade]})


@pytest.mark.parametrize("channel", ["INTERACTIVE_UI", "VOICE"])
def test_missing_observation_keeps_delivery_inconclusive(tmp_path, channel):
    batch = _sample(tmp_path, channel)
    for key in ("first_text_ms", "render_ms", "first_sound_ms", "latency_ms"):
        del batch["site"][0][key]
    receipt = convert(**batch).receipts[0]
    assert receipt.milestones == {} and receipt.latency_ms is None
    batch["grades"] = [_grade(batch, receipt)]
    result = convert(**batch).receipts[0]
    assert result.status == "FINAL" and result.verdict(channel)[0] == "INCONCLUSIVE"
    assert "evidence" not in batch["grades"][0]["checks"]
    batch["grades"][0]["checks"]["evidence"] = "PASS"
    with pytest.raises(ValueError):
        convert(**batch)


@pytest.mark.parametrize(
    "channel,key,value",
    [
        ("COACH", "latency_ms", True),
        ("COACH", "latency_ms", 86_400_001),
        ("COACH", "first_text_ms", 1.0),
        ("COACH", "render_ms", 0),
        ("INTERACTIVE_UI", "first_sound_ms", 10),
        ("INTERACTIVE_UI", "render_ms", 1201),
        ("INTERACTIVE_UI", "render_ms", -1),
        ("VOICE", "first_text_ms", 0),
        ("VOICE", "first_sound_ms", "1"),
        ("VOICE", "first_sound_ms", 120001),
        ("VOICE", "first_sound_ms", False),
        ("VOICE", "cost_cny", 0),
        ("VOICE", "cost_cny", "0.000000001"),
    ],
)
def test_invalid_measurement(tmp_path, channel, key, value):
    batch = _sample(tmp_path, channel)
    if channel == "VOICE":
        batch["site"][0]["latency_ms"] = 180000
    batch["site"][0][key] = value
    with pytest.raises(ValueError):
        convert(**batch)
    assert not batch["seen"]


def test_changed_milestone_invalidates_previous_index(tmp_path):
    batch = _sample(tmp_path, "VOICE")
    batch["site"][0].update(first_sound_ms=120000, latency_ms=86_400_000)
    receipt = convert(**batch).receipts[0]
    assert receipt.milestones == {"first_sound_ms": 120000}
    batch["site"][0]["first_sound_ms"] -= 1
    with pytest.raises(ValueError):
        convert(**batch)
    batch.update(seen={}, grades=[_grade(batch, receipt)])
    with pytest.raises(ValueError):
        convert(**batch)


@pytest.mark.parametrize(
    "side,field",
    [
        ("requests", "plan_hash"),
        ("requests", "request_id"),
        ("requests", "channel"),
        ("ah", "case_execution_key"),
        ("ah", "agent_version_id"),
        ("ah", "resolved_spec_hash"),
        ("ah", "status"),
        ("ah", "ah_artifact_hash"),
        ("site", "ah_artifact_hash"),
        ("site", "execution_id"),
        ("site", "request_id"),
        ("site", "evidence_hash"),
        ("site", "checks"),
        ("site", "backend"),
        ("site", "raw"),
        ("site", "status"),
    ],
)
def test_invalid_join_is_atomic_and_error_does_not_echo_input(tmp_path, side, field):
    batch = _sample(tmp_path, n=2)
    batch[side][1][field] = "private-sentinel"
    with pytest.raises(ValueError) as exc:
        convert(**batch)
    assert not batch["seen"] and "private-sentinel" not in str(exc.value)


@pytest.mark.parametrize("side", ["ah", "site", "requests"])
def test_one_sided_or_duplicate(tmp_path, side):
    batch = _sample(tmp_path)
    row = batch[side].pop()
    with pytest.raises(ValueError):
        convert(**batch)
    batch[side].extend([row, row])
    with pytest.raises(ValueError):
        convert(**batch)


@pytest.mark.parametrize(
    "field", ["request_id", "execution_id", "evidence_hash", "ah_artifact_hash"]
)
def test_shared_registry_across_channels(tmp_path, field):
    first = _sample(tmp_path)
    convert(**first)
    baseline = first["seen"].copy()
    second = _sample(tmp_path, "INTERACTIVE_UI", seen=first["seen"])
    for side in ("requests", "site", "ah"):
        if field in second[side][0]:
            second[side][0][field] = first[side][0][field]
    if field == "evidence_hash":
        second["site"][0]["evidence_path"] = first["site"][0]["evidence_path"]
    if field == "ah_artifact_hash":
        second["ah"][0]["ah_artifact_path"] = first["ah"][0]["ah_artifact_path"]
    with pytest.raises(ValueError):
        convert(**second)
    assert first["seen"] == baseline
    for channel in ("INTERACTIVE_UI", "VOICE"):
        assert convert(**_sample(tmp_path, channel, seen=first["seen"]))


def test_trial_freeze_and_common_version_drift(tmp_path):
    batch = _sample(tmp_path)
    for side in ("requests", "ah", "site"):
        batch[side][0]["resolved_spec_hash"] = _digest("changed")
    with pytest.raises(ValueError):
        convert(**batch)
    batch["manifest"]["trials"][0]["resolved_spec_hash"] = _digest("changed")
    with pytest.raises(ValueError):
        convert(**batch)


@pytest.mark.parametrize("side,path", [("site", "evidence_path"), ("ah", "ah_artifact_path")])
def test_file_bytes_and_location_checked_again_for_grade(tmp_path, side, path):
    batch = _sample(tmp_path)
    batch["grades"] = [_grade(batch, convert(**batch).receipts[0])]
    row = batch[side][0]
    relative = row[path]
    target = tmp_path / relative
    for invalid in (str(target), "../" + tmp_path.name + "/" + relative, relative + ":stream"):
        row[path] = invalid
        with pytest.raises(ValueError):
            convert(**batch)
    row[path] = relative
    target.write_bytes(b"changed")
    with pytest.raises(ValueError):
        convert(**batch)


def test_file_alias_forbidden(tmp_path):
    batch = _sample(tmp_path)
    target = tmp_path / batch["site"][0]["evidence_path"]
    (tmp_path / "alias").hardlink_to(target)
    with pytest.raises(ValueError):
        convert(**batch)
