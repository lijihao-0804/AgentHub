"""Offline IF metadata join. The caller authenticates the manifest and artifact producers.

Use immutable local evidence, one shared dict per evaluation, and serial calls. No artifact
content is deserialized here. The caller finishes the external run even when all rows are absent.
"""

import hashlib
import os
import stat
from pathlib import Path, PureWindowsPath
from uuid import UUID

from pydantic import TypeAdapter

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.external import (
    MAX_TRIALS,
    MILESTONES,
    REQUIRED,
    Delivery,
    Digest,
    ExternalPlan,
    Receipt,
)

_KEY = "case_execution_key"
_BASE = {_KEY, "request_id", "plan_hash", "channel", "agent_version_id", "resolved_spec_hash"}
_LINK = _BASE | {"execution_id", "ah_artifact_hash"}
_AH = _LINK | {"status", "ah_artifact_path"}
_SITE = _LINK | {"status", "evidence_path", "evidence_hash"}
_GRADE = {_KEY, "request_id", "channel", "evidence_hash", "checks"}
_TIMES = {"latency_ms"}.union(*MILESTONES.values())
_DIGEST = TypeAdapter(Digest)
_STATUS = TypeAdapter(Receipt.model_fields["status"].annotation)


def _require(ok):
    if not ok:
        raise ValueError


def _uuid(value):
    parsed = UUID(value)
    _require(str(parsed) == value and parsed.int != 0)
    return parsed


def _index(rows, fields, optional=frozenset()):
    _require(type(rows) is list and len(rows) <= MAX_TRIALS)
    result = {}
    for row in rows:
        _require(type(row) is dict and fields <= row.keys() <= fields | optional)
        key = _DIGEST.validate_python(row[_KEY], strict=True)
        _require(key not in result)
        result[key] = row
    return result


def _plan(manifest):
    _require(manifest["schema"] == "external-evaluation-v1")
    plan = ExternalPlan.model_validate({k: manifest[k] for k in ExternalPlan.model_fields})
    _uuid(manifest["request_id"])
    _uuid(manifest["run_id"])
    _DIGEST.validate_python(manifest["plan_hash"], strict=True)
    trials = manifest["trials"]
    _require(type(trials) is list and 1 <= len(trials) <= MAX_TRIALS)
    _require(type(manifest["planned"]) is int and manifest["planned"] == len(trials))
    _require(canonical_json_hash(trials) == manifest["trials_hash"])
    _require(len({t[_KEY] for t in trials}) == len({t["case_key"] for t in trials}) == len(trials))
    if "required_checks" in manifest:
        _require(manifest["required_checks"] == sorted(REQUIRED[plan.channel]))
    return plan


def _local_stat(path):
    info = path.lstat()
    _require(not stat.S_ISLNK(info.st_mode))
    _require(not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))
    return info


def _file_hash(root, relative, cache):
    _require(type(relative) is str and not set('\\:*?"<>|').intersection(relative))
    if relative in cache:
        return cache[relative]
    path = root
    for part in relative.split("/"):
        _require(part and not part.endswith((" ", ".")) and not PureWindowsPath(part).is_reserved())
        path /= part
        info = _local_stat(path)
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size > 0)
    with path.open("rb") as stream:
        _require(os.path.samestat(info, os.fstat(stream.fileno())))
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    cache[relative] = digest
    return digest


def _receipt(request, ah, site, grade, root, cache):
    _require(all(ah[k] == v for k, v in request.items()))
    _require(all(site[k] == ah[k] for k in _LINK))
    _DIGEST.validate_python(ah["execution_id"], strict=True)
    _STATUS.validate_python(ah["status"], strict=True)
    _require(ah["status"] == "FINAL" or ah["status"] == site["status"])
    _require(_file_hash(root, ah["ah_artifact_path"], cache) == ah["ah_artifact_hash"])
    _require(_file_hash(root, site["evidence_path"], cache) == site["evidence_hash"])
    metrics = {k: site.get(k) for k in _TIMES | {"cost_cny"}}
    milestones = {k: site[k] for k in _TIMES - {"latency_ms"} if site.get(k) is not None}
    _require(milestones.keys() <= set(MILESTONES[request["channel"]]))
    evidence = canonical_json_hash(
        {
            "schema": "if-v3-evidence-v1",
            **request,
            "execution_id": ah["execution_id"],
            "ah_artifact_hash": ah["ah_artifact_hash"],
            "if_artifact_hash": site["evidence_hash"],
            "ah_status": ah["status"],
            "status": site["status"],
            **metrics,
        }
    )
    checks = {}
    if grade is not None:
        _require(site["status"] == "FINAL" and grade["evidence_hash"] == evidence)
        _require(all(grade[k] == request[k] for k in (_KEY, "channel", "request_id")))
        _require(type(grade["checks"]) is dict)
        checks = grade["checks"].copy()
        # The label remains the assessor's. A missing display/playback observation cannot
        # substantiate a complete pass, even when the business operation returned a final.
        witness = {"INTERACTIVE_UI": "render_ms", "VOICE": "first_sound_ms"}.get(site["channel"])
        if witness and metrics[witness] is None:
            _require(checks.setdefault("evidence", "INCONCLUSIVE") != "PASS")
    return Receipt(
        case_execution_key=request[_KEY],
        agent_version_id=request["agent_version_id"],
        resolved_spec_hash=request["resolved_spec_hash"],
        evidence_hash=evidence,
        status=site["status"],
        checks=checks,
        latency_ms=metrics["latency_ms"],
        milestones=milestones,
        cost_cny=metrics["cost_cny"],
    )


def convert(manifest, requests, ah, site, grades=None, *, evidence_root, seen) -> Delivery | None:
    """Join a full plan in trial order. grades=None gives an ungraded evidence index.

    Missing pairs stay in the frozen denominator. Invalid bindings reject the entire batch.
    The same seen dict must cover all channels, including the indexing and grading passes.
    """
    try:
        _require(type(seen) is dict and type(manifest) is dict)
        plan = _plan(manifest)
        plan_hash = manifest["plan_hash"]
        registered = _index(requests, _BASE)
        platform = _index(ah, _AH)
        delivered = _index(site, _SITE, _TIMES | {"cost_cny"})
        judged = _index([] if grades is None else grades, _GRADE)
        _require(registered.keys() == {t[_KEY] for t in manifest["trials"]})
        _require(judged.keys() <= platform.keys() == delivered.keys() <= registered.keys())
        root = Path(evidence_root).absolute()
        _require(not root.drive.startswith("\\\\") and ".." not in root.parts)
        for parent in (*reversed(root.parents), root):
            _require(stat.S_ISDIR(_local_stat(parent).st_mode))

        pending = {}

        def bind(kind, key, value):
            identity = (kind, key)
            _require(seen.get(identity, value) == value)
            _require(pending.setdefault(identity, value) == value)

        bind("plan", plan_hash, canonical_json_hash(manifest))
        bind("request", manifest["request_id"], ("plan", plan_hash))
        receipts, cache = [], {}
        for trial in manifest["trials"]:
            key = trial[_KEY]
            row = registered[key]
            _require(row["plan_hash"] == plan_hash and row["channel"] == plan.channel)
            _require(_uuid(row["request_id"]).version == 4)
            _uuid(trial["agent_version_id"])
            _DIGEST.validate_python(trial["resolved_spec_hash"], strict=True)
            _require(all(row[k] == trial[k] for k in ("agent_version_id", "resolved_spec_hash")))
            bind("trial", key, canonical_json_hash(row))
            bind("request", row["request_id"], ("trial", key))
            if key not in platform:
                _require(("result", key) not in seen)
                continue
            a, s = platform[key], delivered[key]
            receipt = _receipt(row, a, s, judged.get(key), root, cache)
            bind("result", key, receipt.evidence_hash)
            bind("execution", a["execution_id"], key)
            bind("file", a["ah_artifact_hash"], ("ah", plan_hash))
            bind("file", s["evidence_hash"], ("if", key))
            receipts.append(receipt)
        result = (
            Delivery(
                plan_hash=plan_hash,
                client_build=plan.client_build,
                method_hash=plan.method_hash,
                receipts=receipts,
            )
            if receipts
            else None
        )
        seen.update(pending)
        return result
    except (
        ValueError,
        TypeError,
        LookupError,
        AttributeError,
        OSError,
        ArithmeticError,
        RecursionError,
    ):
        # Neither Pydantic input excerpts nor raw filesystem errors may leave the adapter.
        raise ValueError("Invalid IF V3 metadata, evidence or binding.") from None
