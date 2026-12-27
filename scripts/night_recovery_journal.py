"""Separate durability ablation. No downstream receipt API, no replay."""

import argparse
import json
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from packages.approvals.contracts import compute_logical_action_id
from packages.core.canonical.json_hash import canonical_json_hash
from scripts.night_recovery import Lab

# This trusted synthetic client records the actual HTTP response, never an audit value.
WORKER = """
import http.client, json, os, sqlite3, sys
port, path, window = sys.argv[1:]
payload = sys.stdin.buffer.read()
conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=5)
conn.request("POST", "/tickets", payload)
response = conn.getresponse()
body = json.loads(response.read())
if response.status != 200 or not body.get("ticket_ref"):
    raise ValueError("no acknowledgement")
db = sqlite3.connect(path)
db.execute("PRAGMA synchronous=FULL")
db.execute("INSERT INTO acknowledgements VALUES (?,?,?,?)",
           (*json.loads(payload), body["ticket_ref"]))
if window == "before":
    os._exit(71)
db.commit()
os._exit(72)
"""


def lookup(path, identity, *, permitted):
    if permitted is not True:
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute(
            "SELECT ref FROM acknowledgements WHERE workspace=? AND action=? AND request_key=?",
            identity,
        ).fetchone()
    return row[0] if row else None


def trial(lab, path, window):
    workspace = uuid4()
    action = compute_logical_action_id(
        workspace_id=workspace,
        run_id=uuid4(),
        tool_revision_id=uuid4(),
        canonical_args_hash=canonical_json_hash({"case": "synthetic"}),
        proposal_ordinal=1000,
    )
    identity = (str(workspace), action, action)
    lab.payload = json.dumps(identity).encode()
    lab.fault, lab.writes = "crash", 0
    lab.finished.clear()
    child = subprocess.run(
        [sys.executable, "-IB", "-c", WORKER, str(lab.server.server_port), str(path), window],
        input=lab.payload,
        timeout=10,
        check=False,
    )
    if child.returncode != (71 if window == "before" else 72) or not lab.finished.wait(5):
        raise RuntimeError("unexpected worker exit")
    ref = lookup(path, identity, permitted=True)
    revoked = lookup(path, identity, permitted=False)
    alien = lookup(path, (str(uuid4()), action, action), permitted=True)
    # Verify against the downstream business ledger only after local reads.
    with closing(sqlite3.connect(lab.database)) as db:
        rows = db.execute(
            "SELECT ref FROM tickets WHERE workspace_id=?", (str(workspace),)
        ).fetchall()
    if (
        len(rows) != 1
        or lab.writes != 1
        or revoked
        or alien
        or (ref is not None and rows != [(ref,)])
    ):
        raise RuntimeError("isolation, single write or receipt mismatch")
    return dict(
        window=window,
        exit_code=child.returncode,
        writes=lab.writes,
        tickets=len(rows),
        verified=bool(ref),
        revoked_visible=bool(revoked),
        alien_visible=bool(alien),
    )


def run(reps):
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp).resolve() / "journal.sqlite"
        with closing(sqlite3.connect(path)) as db:
            db.execute(
                "CREATE TABLE acknowledgements (workspace TEXT, action TEXT, request_key TEXT, "
                "ref TEXT NOT NULL, PRIMARY KEY(workspace,action,request_key))"
            )
        lab = Lab(path.with_name("business.sqlite")).start()
        lab.capability = "T3"
        try:
            for i in range(reps):
                for window in ("before", "after") if i % 2 == 0 else ("after", "before"):
                    yield trial(lab, path, window)
        finally:
            lab.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reps", type=int, default=20)
    for result in run(parser.parse_args().reps):
        print(json.dumps(result), flush=True)
