"""Synthetic laboratory report. No provider requests or holdout packets."""

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash as digest
from scripts import voice_publish_report as release


def _base(tmp_path, *, listen="听到回答", vote="uncertain", verdict="uncertain"):
    measured = {"id": "synthetic", "outcome": "SUCCEEDED", "expected": "answer", "actual": "answer"}
    blind = {"id": "synthetic", "question": "示例问句", "expected": "answer", "listen": listen}
    a, b = {"verdict": "pass"}, {"verdict": vote}
    for filename, obj in (("measure", measured), ("blind", blind), ("judgeA", a), ("judgeB", b)):
        packet = [blind] if filename == "blind" else {"synthetic": obj}
        (tmp_path / f"{filename}.json").write_text(json.dumps(packet), encoding="utf8")
    evidence = digest([measured, blind, a, b])
    case = {"verdict": verdict, "evidence": evidence}
    return {
        "validated": {
            "ids": [digest("synthetic")],
            "rows_hash": digest([{"id": "synthetic", "question": "示例问句"}]),
        },
        "results": {"cases": {digest("synthetic"): case}},
    }


def test_both_independent_votes_and_original_measurement_are_bound(tmp_path):
    events = _base(tmp_path)
    scores, cases = release._evidence(tmp_path, events)
    assert list(scores) == list(cases) == ["synthetic"]
    assert cases["synthetic"]["verdict"] == "uncertain"
    assert "示例问句" not in str((scores, cases))
    events["results"]["cases"][digest("synthetic")]["verdict"] = "pass"
    with pytest.raises(ValueError):
        release._evidence(tmp_path, events)


@pytest.mark.parametrize("filename", ["blind", "measure", "judgeA", "judgeB"])
def test_tampered_grade_or_result_cannot_be_republished(tmp_path, filename):
    events = _base(tmp_path)
    file = tmp_path / f"{filename}.json"
    data = json.loads(file.read_text())
    if filename == "blind":
        data[0]["listen"] = "changed"
    else:
        data["synthetic"]["extra"] = True
    file.write_text(json.dumps(data), encoding="utf8")
    with pytest.raises(ValueError):
        release._evidence(tmp_path, events)


def test_mismatched_workspace_rejected_even_before_database_read():
    with pytest.raises(ValueError):
        release._platform(None, uuid4(), {}, {"workspace_id": str(uuid4())}, "a" * 64)


def test_exposure_alone_is_not_a_score(monkeypatch, tmp_path):
    monkeypatch.setattr(release, "audit", lambda *_: dict(sealed={}, exposed={}, validated={}))
    with pytest.raises(ValueError):
        release.publish(None, uuid4(), tmp_path, tmp_path, "a" * 64)


@pytest.mark.parametrize("listen", ["", " \t\n　", None, True, 1, ["text"], {"text": "x"}])
def test_even_consistent_digest_and_two_passes_cannot_replace_speech(tmp_path, listen):
    events = _base(tmp_path, listen=listen, vote="pass", verdict="pass")
    with pytest.raises(ValueError):
        release._evidence(tmp_path, events)


@pytest.mark.parametrize("listen", ["", "　 ", None])
def test_missing_speech_stays_in_the_error_denominator(tmp_path, listen):
    events = _base(tmp_path, listen=listen, vote="pass", verdict="error")
    _, cases = release._evidence(tmp_path, events)
    assert cases["synthetic"]["verdict"] == "error"


@pytest.fixture
def original(tmp_path, monkeypatch):
    """An old candidate with an independent platform manifest. Never expose a packet."""
    workspace, version = uuid4(), uuid4()
    events = _base(tmp_path)
    candidate = dict(
        build="a" * 40,
        version=str(version),
        spec="b" * 64,
        plan="c" * 64,
        evaluators={"review": "v1", "listen": "v2"},
    )
    prices = {"currency": "CNY", "rates": {"historical": "0.1"}}
    cards = {"public_cards.py": "d" * 64, "interview_cards.py": "e" * 64}
    files = {"q": "a" * 64, "r": "b" * 64}
    manifest = dict(
        schema=release.SCHEMA,
        split="HOLDOUT",
        candidate=candidate,
        files=files,
        dataset_hash=digest(files),
        voice_profile_hash="3" * 64,
        pricing=prices,
        pricing_hash=digest(prices),
        knowledge=cards,
        knowledge_hash=digest(cards),
    )
    seal = digest(manifest)
    events.update(sealed={"manifest": manifest}, exposed={"exposure": 1})
    for event in events.values():
        event["seal_id"] = seal
    meta = dict(
        manifest_hash=seal,
        executor="external-voice",
        ledger_verified=True,
        voice_profile_hash=manifest["voice_profile_hash"],
        rows_hash=events["validated"]["rows_hash"],
        voice_pricing=prices,
        voice_pricing_hash=digest(prices),
        voice_knowledge_hash=digest(cards),
        voice_evaluators=dict(candidate["evaluators"]),
        plan_hash=candidate["plan"],
    )
    platform = {"evaluator_versions": {"native": "v1"}}
    binding = dict(
        **meta,
        workspace_id=str(workspace),
        count=1,
        agent_version_id=str(version),
        resolved_spec_hash=candidate["spec"],
        build=candidate["build"],
        experiment_id=str(uuid4()),
        dataset_hash="4" * 64,
        pricing_hash="5" * 64,
        experiment_hash="6" * 64,
        variant_hash="7" * 64,
        evaluator_hash=digest(platform),
        split="HOLDOUT",
        purpose="HOLDOUT_VALIDATION",
        dataset_status="PUBLISHED",
        experiment_status="READY",
        run_status="CANCELLED",
        platform_case_results=0,
        exposure_index=1,
        used_exposures=1,
        max_exposures=1,
    )
    db_row = (
        binding["experiment_hash"],
        platform,
        binding["variant_hash"],
        meta,
        candidate["spec"],
        version,
        binding["pricing_hash"],
        binding["dataset_hash"],
        candidate["build"],
        uuid4(),
    )
    item = (
        "synthetic",
        {"question": "示例问句"},
        {"answer": "external-voice-rubric:" + seal},
        dict(manifest_hash=seal, source_id="synthetic", source_kind="synthetic"),
        "HOLDOUT",
    )
    connection = Mock()
    connection.execute.side_effect = [SimpleNamespace(fetchall=lambda: [db_row]), [item]]
    writer = Mock()
    monkeypatch.setattr(release, "publish_benchmark", writer)

    def run(*, verify=False):
        (tmp_path / "binding-platform.json").write_text(json.dumps(binding), encoding="utf8")
        ledger = tmp_path / release._DB
        with closing(sqlite3.connect(ledger)) as db, db:
            db.execute(
                "CREATE TABLE events (seal TEXT, kind TEXT, body TEXT, PRIMARY KEY(seal,kind))"
            )
            db.executemany(
                "INSERT INTO events VALUES (?,?,?)",
                [(seal, k, json.dumps(v)) for k, v in events.items()],
            )
        before = ledger.read_bytes()
        method = release.verify if verify else release.publish
        try:
            return method(connection, workspace, tmp_path, tmp_path, seal)
        finally:
            assert ledger.read_bytes() == before

    return SimpleNamespace(run=run, meta=meta, binding=binding, events=events, writer=writer)


def test_historic_report_can_be_verified_without_publishing(original):
    report = original.run(verify=True)
    original.writer.assert_not_called()
    assert report["uncertain"] == report["total"] == 1
    assert report["seal_id"] == original.binding["manifest_hash"]
    assert report["evaluator_hash"] == original.binding["evaluator_hash"]
    assert "voice_evaluators" not in report


def test_publication_only_writes_verified_counters(original):
    original.run()
    original.writer.assert_called_once()
    workspace, report = original.writer.call_args.args
    assert str(workspace) == original.binding["workspace_id"]
    assert report["uncertain"] == 1 and report["passed"] == 0
    assert report["build"] == original.binding["build"]
    assert "示例问句" not in str(report) and "听到回答" not in str(report)


def test_candidate_cannot_be_replaced_in_original_ledger(original):
    original.events["sealed"]["manifest"]["candidate"]["evaluators"]["review"] = "other"
    with pytest.raises(ValueError):
        original.run()
    original.writer.assert_not_called()


@pytest.mark.parametrize("side", ["meta", "binding", "both"])
@pytest.mark.parametrize(
    ("field", "wrong"),
    [
        ("ledger_verified", False),
        ("ledger_verified", 1),
        ("ledger_verified", None),
        ("voice_evaluators", {"review": "v2", "listen": "v2"}),
        ("voice_evaluators", None),
        ("plan_hash", "0" * 64),
        ("voice_knowledge_hash", "0" * 64),
        ("voice_pricing_hash", "0" * 64),
    ],
)
def test_unverified_or_drifted_original_binding_is_never_published(original, side, field, wrong):
    for target in ("meta", "binding"):
        if side in (target, "both"):
            source = getattr(original, target)
            if wrong is None:
                del source[field]
            else:
                source[field] = wrong
    with pytest.raises(ValueError):
        original.run()
    original.writer.assert_not_called()


@pytest.mark.parametrize("value", [True, 0, 2, 1.0, None])
def test_only_one_confirmed_exposure_can_publish(original, value):
    original.events["exposed"]["exposure"] = value
    with pytest.raises(ValueError):
        original.run()
    original.writer.assert_not_called()
