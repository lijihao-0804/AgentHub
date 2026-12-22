"""Verify a completed external speech evaluation and publish counters only.

Invoke publish(connection, workspace_id, ledger_root, packet_dir, seal_id) with
a trusted read-only psycopg connection to the isolated evaluation database.
A historic voice build need not be checked out. No inference, new exposure,
text executor result, SQL write, or cross-workspace import takes place.
"""

from pathlib import Path
from uuid import UUID

from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.evaluation.voice_benchmark import build_benchmark
from packages.evaluation.voice_snapshot import publish_benchmark
from scripts.coach_probe import _decode
from scripts.voice_holdout import SCHEMA, _check, audit

# Join back to the platform, not just the binding file. A cancelled native run
# records the exposure but does not masquerade as a completed text benchmark.
_QUERY = """
SELECT e.spec_hash, e.evaluator_manifest, v.variant_hash, v.variant_metadata,
       v.resolved_spec_hash, v.agent_version_id, v.pricing_snapshot_hash,
       d.content_hash, r.git_commit, d.id
FROM evaluation_experiments e
JOIN evaluation_experiment_variants v ON v.experiment_id=e.id AND v.workspace_id=e.workspace_id
JOIN evaluation_experiment_runs r ON r.experiment_id=e.id AND r.workspace_id=e.workspace_id
JOIN evaluation_dataset_versions d ON d.id=e.dataset_version_id AND d.workspace_id=e.workspace_id
JOIN evaluation_experiment_holdout_exposures x ON x.experiment_run_id=r.id
  AND x.workspace_id=e.workspace_id AND x.experiment_id=e.id AND x.dataset_version_id=d.id
JOIN evaluation_holdout_budgets b ON b.dataset_version_id=d.id AND b.workspace_id=e.workspace_id
WHERE e.workspace_id=%(workspace_id)s AND e.id=%(experiment_id)s
  AND v.id=%(variant_id)s AND r.id=%(run_id)s AND d.id=%(dataset_version_id)s
  AND x.id=%(exposure_id)s AND b.id=%(budget_id)s AND d.dataset_id=%(dataset_id)s
  AND x.exposure_index=1 AND b.used_exposures=1 AND b.max_exposures=1
  AND x.purpose=e.purpose AND v.pricing_snapshot_id=%(pricing_snapshot_id)s
  AND d.status='PUBLISHED' AND e.status='READY' AND r.status='CANCELLED'
  AND e.split='HOLDOUT' AND r.split=e.split AND e.purpose='HOLDOUT_VALIDATION'
  AND r.purpose=e.purpose AND d.content_hash=e.dataset_content_hash
  AND d.schema_version=e.dataset_schema_version AND r.dataset_hash=d.content_hash
  AND r.dataset_version_id=d.id AND r.experiment_spec_hash=e.spec_hash
  AND e.build_sha=r.git_commit
  AND NOT EXISTS (SELECT 1 FROM evaluation_experiment_case_results cr
                  WHERE cr.workspace_id=e.workspace_id AND cr.experiment_run_id=r.id)
"""
_ITEMS = """
SELECT case_key, input, expected, source_provenance, split FROM evaluation_dataset_items
WHERE workspace_id=%s AND dataset_version_id=%s ORDER BY ordinal
"""


def _file(directory, name):
    path = directory / name
    _check(path.is_file() and not path.is_symlink() and path.stat().st_size <= 16_000_000)
    return _decode(path.read_text(encoding="utf-8"))


def _platform(connection, workspace_id, manifest, binding, seal):
    _check(isinstance(workspace_id, UUID) and str(workspace_id) == binding["workspace_id"])
    rows = connection.execute(_QUERY, binding).fetchall()
    _check(len(rows) == 1)
    spec, rubric, variant, meta, resolved, version, pricing, dataset, build, dataset_id = rows[0]
    candidate = manifest["candidate"]
    _check(
        spec == binding["experiment_hash"]
        and digest(rubric) == binding["evaluator_hash"]
        and variant == binding["variant_hash"]
        and pricing == binding["pricing_hash"]
        and dataset == binding["dataset_hash"]
        and resolved == binding["resolved_spec_hash"] == candidate["spec"]
        and str(version) == candidate["version"] == binding["agent_version_id"]
        and build == candidate["build"] == binding["build"]
        and meta["manifest_hash"] == binding["manifest_hash"] == seal
        and meta["executor"] == binding["executor"] == "external-voice"
        and meta["voice_pricing"] == binding["voice_pricing"] == manifest["pricing"]
        and meta["voice_profile_hash"]
        == binding["voice_profile_hash"]
        == manifest["voice_profile_hash"]
        and digest(manifest["pricing"]) == manifest["pricing_hash"]
        and digest(manifest["knowledge"]) == manifest["knowledge_hash"]
        and meta["rows_hash"] == binding["rows_hash"]
    )
    questions = []
    for key, value, expected, source, split in connection.execute(
        _ITEMS, (workspace_id, dataset_id)
    ):
        _check(
            source["manifest_hash"] == seal
            and source["source_id"] == key
            and source["source_kind"] == "synthetic"
            and split == "HOLDOUT"
            and expected["answer"] == "external-voice-rubric:" + seal
        )
        questions.append({"id": key, "question": value["question"]})
    _check(digest(questions) == binding["rows_hash"] and len(questions) == binding["count"])


def _evidence(folder, events):
    scores = _file(folder, "measure.json")
    rows = _file(folder, "blind.json")
    a, b = _file(folder, "judgeA.json"), _file(folder, "judgeB.json")
    cases = events["results"]["cases"]
    _check(len(rows) == len(scores) == len(cases) > 0)
    _check(set(scores) == set(a) == set(b))
    _check({digest(k) for k in scores} == set(cases) == set(events["validated"]["ids"]))
    _check(
        digest([{"id": r["id"], "question": r["question"]} for r in rows])
        == events["validated"]["rows_hash"]
    )
    by_id = {}
    for row in rows:
        key = row["id"]
        grade = cases[digest(key)]
        measure = scores[key]
        votes = [a[key]["verdict"], b[key]["verdict"]]
        _check(key not in by_id and grade["evidence"] == digest([measure, row, a[key], b[key]]))
        _check(measure["expected"] == row["expected"] and measure["id"] == key)
        _check(all(v in {"pass", "fail", "uncertain"} for v in votes))
        if not row["listen"] or measure["outcome"] != "SUCCEEDED":
            result = "error"
        elif "fail" in votes or row["expected"] != measure["actual"]:
            result = "fail"
        else:
            result = "uncertain" if "uncertain" in votes else "pass"
        _check(result == grade["verdict"])
        by_id[key] = grade
    return scores, by_id


def publish(connection, workspace_id: UUID, ledger_root: Path, packet_dir: Path, seal_id: str):
    """Trusted offline task. Direct file access is never exposed as an HTTP API."""
    events = audit(ledger_root, seal_id)
    _check(events.keys() == {"sealed", "exposed", "validated", "results"})
    manifest = events["sealed"]["manifest"]
    _check(manifest["schema"] == SCHEMA and manifest["split"] == "HOLDOUT")
    binding = _file(packet_dir, "binding-platform.json")
    _check(events["validated"]["rows_hash"] == binding["rows_hash"])
    _platform(connection, workspace_id, manifest, binding, seal_id)
    scores, cases = _evidence(packet_dir, events)
    report = build_benchmark(binding, seal_id, scores, cases)
    return publish_benchmark(workspace_id, report)
