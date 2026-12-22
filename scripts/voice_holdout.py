"""Operator-side one-shot voice HOLDOUT. No platform DatasetVersion or Experiment.

Use one durable, access-restricted root per installation. Keep voice-holdout.sqlite3
across builds and releases. Never copy a packet to a fresh ledger for another run.
Only an independent custodian uses this API, in a fresh process on the frozen build.
Development uses separate synthetic packets and temporary roots. No network calls.

seal(root, {"q": q_sha256, "r": r_sha256}, candidate) uses author-supplied raw
digests without opening root/sealed/{q,r}.json. Candidate contains full git build,
version (published UUID), spec (resolved hash), plan (frozen protocol hash) and
evaluators (name -> version). The operator attests publication and plan provenance.
expose(root, seal_id) returns id/question only. Send just question to inference.
record_results(root, seal_id, {id: {"verdict": "pass", "evidence": sha256}}) once;
hash the private per-case evidence including reviewer decisions, even for errors.
audit(root, seal_id) returns the frozen manifest and recorded events without text.

Like scripts.coach_holdout._consume, spend before file I/O, even on crashes.
Use SQLite's single-writer transaction for both files and each later transition:
https://www.sqlite.org/lang_transaction.html
Dataset identity by digest: https://github.com/mlflow/mlflow/blob/master/mlflow/data/dataset.py
"""

import re
import sqlite3
import subprocess
import unicodedata
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.evaluation.build_identity import EnvironmentBuildIdentityProvider
from packages.voice import profile
from scripts.coach_probe import _decode, _id

SCHEMA = "voice-local-holdout-v1"
_DB = "voice-holdout.sqlite3"
_ROOT = Path(__file__).resolve().parents[1]


def _check(ok):
    if not ok:
        raise ValueError("Invalid voice holdout binding, packet or transition")


def _text(value):
    return type(value) is str and value and value.strip() == value


def _digest(value):
    return type(value) is str and re.fullmatch("[a-f0-9]{64}", value)


def _snapshot(candidate):
    _check(
        type(candidate) is dict
        and candidate.keys() == {"build", "version", "spec", "plan", "evaluators"}
    )
    _check(_text(candidate["version"]))
    _id(candidate["version"])
    _check(_digest(candidate["spec"]) and _digest(candidate["plan"]))
    evaluators = candidate["evaluators"]
    _check(type(evaluators) is dict and evaluators)
    for name, version in evaluators.items():
        _check(_text(name) and _text(version) and version.lower() not in ("latest", "main", "head"))
    build = EnvironmentBuildIdentityProvider().get_build_sha()
    _check(build and build == candidate["build"] and re.fullmatch("[a-f0-9]{40}", build))
    _check(
        subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=_ROOT).decode().strip() == build
    )
    _check(
        not subprocess.check_output(
            ["git", "status", "--porcelain", "--", "packages", "apps", "scripts/voice*.py"],
            cwd=_ROOT,
        )
    )
    folder = Path(profile.__file__).parent
    cards = {
        path.name: sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        for path in folder.glob("*cards*.py")
    }
    _check({"public_cards.py", "interview_cards.py"} <= cards.keys())
    prices = {"currency": "CNY", "rates": dict(profile.PRICES)}
    return dict(
        candidate=candidate,
        voice_profile_hash=profile.voice_profile_hash(),
        knowledge=cards,
        knowledge_hash=canonical_json_hash(cards),
        pricing=prices,
        pricing_hash=canonical_json_hash(prices),
    )


@contextmanager
def _transaction(root, *, create=False):
    path = Path(root) / _DB
    mode = "rwc" if create else "rw"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True)) as db:
        db.execute("PRAGMA synchronous=FULL")
        with db:
            db.execute("BEGIN IMMEDIATE")
            if create:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS events (seal TEXT, kind TEXT, "
                    "body TEXT NOT NULL, PRIMARY KEY(seal,kind))"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS spent (digest TEXT PRIMARY KEY, seal TEXT NOT NULL)"
                )
            try:
                yield db
            except sqlite3.IntegrityError:
                raise ValueError("Voice holdout already sealed, exposed or scored") from None


def _append(db, key, kind, **fields):
    body = dict(at=datetime.now(UTC).isoformat(), seal_id=key, **fields)
    db.execute("INSERT INTO events VALUES(?,?,?)", (key, kind, canonical_json(body)))
    return canonical_json_hash(body)


def _read(db, key):
    _check(_digest(key))
    rows = db.execute("SELECT kind, body FROM events WHERE seal=?", (key,))
    events = {kind: _decode(body) for kind, body in rows}
    _check("sealed" in events and canonical_json_hash(events["sealed"]["manifest"]) == key)
    _check(all(event["seal_id"] == key for event in events.values()))
    return events


def audit(root, seal_id):
    with _transaction(root) as db:
        return _read(db, seal_id)


def seal(root, digests, candidate):
    _check(type(digests) is dict and digests.keys() == {"q", "r"})
    _check(all(map(_digest, digests.values())) and digests["q"] != digests["r"])
    manifest = dict(
        schema=SCHEMA,
        split="HOLDOUT",
        files=digests,
        dataset_hash=canonical_json_hash(digests),
        **_snapshot(candidate),
    )
    key = canonical_json_hash(manifest)
    with _transaction(root, create=True) as db:
        _append(db, key, "sealed", manifest=manifest)
        db.executemany("INSERT INTO spent VALUES(?,?)", [(v, key) for v in digests.values()])
    return key


def _packet(root, name, digest):
    data = (Path(root) / "sealed" / (name + ".json")).read_bytes()
    _check(sha256(data).hexdigest() == digest)
    try:
        return _decode(data)
    except ValueError:
        raise ValueError("Invalid sealed JSON") from None


def _inputs(questions, rubrics):
    _check(type(questions) is list and questions and type(rubrics) is dict)
    inputs = {}
    for row in questions:
        _check(type(row) is dict and row.keys() == {"id", "question", "topic", "mode"})
        _check(all(map(_text, row.values())))
        key = row["id"]
        _check(key not in inputs and key in rubrics)
        rubric = rubrics[key]
        _check(type(rubric) is dict and rubric.keys() == {"must", "veto", "source"})
        for field in ("must", "veto"):
            _check(type(rubric[field]) is list and all(map(_text, rubric[field])))
        _check(rubric["must"] and _text(rubric["source"]))
        url = urlsplit(rubric["source"])
        _check(url.scheme in ("http", "https") and url.hostname and url.username is None)
        inputs[key] = row["question"]
    _check(inputs.keys() == rubrics.keys())
    return inputs


def expose(root, seal_id, *, packet_root=None):
    """Share one spent ledger across immutable, separately stored packets."""
    with _transaction(root) as db:
        events = _read(db, seal_id)
        _check(events.keys() == {"sealed"})
        manifest = events["sealed"]["manifest"]
        _check(manifest["schema"] == SCHEMA and manifest["split"] == "HOLDOUT")
        for field, value in _snapshot(manifest["candidate"]).items():
            _check(manifest[field] == value)
        files = manifest["files"]
        spent = db.execute("SELECT digest FROM spent WHERE seal=?", (seal_id,))
        _check({row[0] for row in spent} == set(files.values()))
        _append(db, seal_id, "exposed", exposure=1)
    # No transaction spanning packet I/O. A read error cannot roll back exposure.
    source = root if packet_root is None else packet_root
    inputs = _inputs(_packet(source, "q", files["q"]), _packet(source, "r", files["r"]))
    rows = [dict(id=k, question=v) for k, v in inputs.items()]
    with _transaction(root) as db:
        # Prevent rewrapping the same questions with different IDs/order or rubrics.
        for question in inputs.values():
            normalized = " ".join(unicodedata.normalize("NFKC", question).split())
            db.execute("INSERT INTO spent VALUES(?,?)", (canonical_json_hash(normalized), seal_id))
        _append(
            db,
            seal_id,
            "validated",
            ids=list(map(canonical_json_hash, inputs)),
            rows_hash=canonical_json_hash(rows),
        )
    return rows


def record_results(root, seal_id, results):
    with _transaction(root) as db:
        events = _read(db, seal_id)
        _check(events.keys() == {"sealed", "exposed", "validated"})
        _check(type(results) is dict and all(map(_text, results)))
        _check(set(map(canonical_json_hash, results)) == set(events["validated"]["ids"]))
        cases = {}
        for key, row in results.items():
            _check(type(row) is dict and row.keys() == {"verdict", "evidence"})
            _check(row["verdict"] in ("pass", "fail", "uncertain", "error"))
            _check(_digest(row["evidence"]))
            cases[canonical_json_hash(key)] = row
        return _append(db, seal_id, "results", cases=cases)
