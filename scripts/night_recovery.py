"""Local-only paired recovery lab. See --help. No user-selectable network targets."""

import argparse
import asyncio
import json
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing
from http.client import HTTPConnection, RemoteDisconnected
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from packages.agent_runtime.night_recovery import verify_ticket
from tests.support.runtime_recovery_http import RuntimeTicketServer

FAULTS = ("disconnect", "timeout", "crash")
READS = (
    "ok",
    "missing",
    "denied",
    "unavailable",
    "wrong_workspace",
    "wrong_action",
    "wrong_key",
    "empty",
    "changed",
)
CRASH = """
import http.client, os, sys
conn = http.client.HTTPConnection("127.0.0.1", int(sys.argv[1]), timeout=5)
conn.request("POST", "/tickets", sys.stdin.buffer.read())
res = conn.getresponse()
if res.status == 200 and res.read():
    os._exit(73)
raise RuntimeError("commit not observed")
"""


class Lab(RuntimeTicketServer):
    """Reuse the E25 SQLite writer, lookup and loopback receipt transport."""

    def start(self):
        lab = self
        self.capability = "T2"  # intentionally no downstream deduplication
        self.committed = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, code, body=None):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path != "/tickets" or body != lab.payload:
                    self.reply(400)
                    return
                lab.writes += 1
                ref, _ = lab.write(*json.loads(body))
                lab.committed.set()
                try:
                    if lab.fault == "crash":
                        self.reply(200, {"ticket_ref": ref})
                    else:
                        if lab.fault == "timeout":
                            lab.release.wait(5)
                        self.connection.shutdown(socket.SHUT_WR)
                finally:
                    lab.finished.set()

            def do_GET(self):
                mode = lab.modes[min(lab.gets, len(lab.modes) - 1)]
                lab.gets += 1
                if mode in ("missing", "denied", "unavailable"):
                    self.reply({"missing": 404, "denied": 403, "unavailable": 503}[mode])
                    return
                with closing(sqlite3.connect(lab.database)) as db:
                    ticket = lab.lookup(
                        db,
                        self.headers.get("X-AgentHub-Workspace-Id"),
                        self.headers.get("X-AgentHub-Logical-Action-Id"),
                        self.path.removeprefix("/receipts/"),
                    )
                if not ticket:
                    self.reply(404)
                    return
                ref, workspace, action, key = ticket
                if mode == "changed":
                    ref = "T-" + "0" * 32
                self.reply(
                    200,
                    dict(
                        workspace_id=str(uuid4()) if mode == "wrong_workspace" else workspace,
                        logical_action_id="other" if mode == "wrong_action" else action,
                        idempotency_key="other" if mode == "wrong_key" else key,
                        found=True,
                        status="SUCCEEDED",
                        receipt={} if mode == "empty" else {"ticket_ref": ref},
                    ),
                )

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def inject(self, fault, identity):
        self.fault, self.writes = fault, 0
        self.payload = json.dumps(list(map(str, identity.values()))).encode()
        for event in (self.committed, self.release, self.finished):
            event.clear()
        port = self.server.server_port
        if fault == "crash":
            proc = subprocess.run(
                [sys.executable, "-IB", "-c", CRASH, str(port)],
                input=self.payload,
                timeout=10,
                check=False,
            )
            if proc.returncode != 73:
                raise RuntimeError(f"unexpected worker exit {proc.returncode}")
        else:
            with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
                conn.request("POST", "/tickets", self.payload)
                if not self.committed.wait(5):
                    raise RuntimeError("commit not observed")
                if fault == "timeout":
                    conn.sock.settimeout(0.025)
                try:
                    conn.getresponse()
                except (RemoteDisconnected, TimeoutError) as exc:
                    if not isinstance(
                        exc, RemoteDisconnected if fault == "disconnect" else TimeoutError
                    ):
                        raise
                else:
                    raise RuntimeError("fault not injected")
                finally:
                    self.release.set()
        if not self.finished.wait(5) or not self.committed.is_set():
            raise RuntimeError("incomplete injection")

    async def arm(self, identity, case, retry):
        self.modes, self.gets = case["reads"], 0
        with self.receipt_reader() as (reader, statuses):
            start = time.perf_counter()
            result = await verify_ticket(
                reader if self.modes else None,
                **identity,
                retry_absence=retry,
                permitted=lambda: case.get("authorized", True),
            )
            ms = (time.perf_counter() - start) * 1000
        if len(statuses) != self.gets:
            raise RuntimeError("transport failure")
        return dict(
            ref=result.ticket_ref,
            gets=self.gets,
            statuses=statuses,
            status_pair=result.same_success_status,
            ms=round(ms, 3),
        )

    async def pair(self, case, index):
        identity = dict(
            workspace_id=uuid4(), logical_action_id=uuid4().hex, idempotency_key=uuid4().hex
        )
        self.inject(case["fault"], identity)
        order = "BC" if index % 2 == 0 else "CB"
        arms = {name: await self.arm(identity, case, name == "C") for name in order}
        # Audit runs only after both decisions. Never expose this connection to the policy.
        with closing(sqlite3.connect(self.database)) as db:
            rows = db.execute(
                "SELECT ref FROM tickets WHERE workspace_id=?", (str(identity["workspace_id"]),)
            ).fetchall()
        for arm in arms.values():
            ref = arm.pop("ref")
            match = ref is not None and rows == [(ref,)]
            arm.update(
                auto=match,
                manual=not match,
                ref_match=match,
                false_confirmation=ref is not None and not match,
            )
        return dict(
            id=case["id"],
            fault=case["fault"],
            tickets=len(rows),
            writes=self.writes,
            order=order,
            **arms,
        )


def validate(case):
    if (
        not isinstance(case, dict)
        or set(case) - {"id", "fault", "reads", "authorized"}
        or not isinstance(case.get("id"), str)
        or not 1 <= len(case["id"]) <= 128
        or case.get("fault") not in FAULTS
        or type(case.get("authorized", True)) is not bool
        or not isinstance(case.get("reads"), list)
        or len(case["reads"]) > 3
    ):
        raise ValueError("invalid case")
    for i, mode in enumerate(case["reads"]):
        if mode not in READS or (mode == "changed" and (not i or case["reads"][i - 1] != "ok")):
            raise ValueError("invalid observation")


def development(reps):
    patterns = dict(
        immediate=["ok"],
        lag=["missing", "ok"],
        absent=["missing"],
        no_reader=[],
        revoked=["ok"],
        denied=["denied"],
        outage=["unavailable"],
        workspace=["wrong_workspace"],
        action=["wrong_action"],
        key=["wrong_key"],
        empty=["empty"],
        conflict=["ok", "changed"],
        lost=["ok", "missing"],
        late=["missing", "missing", "ok"],
        revoked_remote=["missing", "ok", "denied"],
    )
    return [
        dict(id=f"{fault}/{label}/{i}", fault=fault, reads=modes, authorized=label != "revoked")
        for i in range(reps)
        for fault in FAULTS
        for label, modes in patterns.items()
    ]


async def run(cases):
    for case in cases:
        validate(case)
    if not cases or len({c["id"] for c in cases}) != len(cases):
        raise ValueError("empty or duplicate cases")
    with tempfile.TemporaryDirectory() as temp:
        lab = Lab(Path(temp) / "tickets.sqlite").start()
        try:
            for i, case in enumerate(cases):
                yield await lab.pair(case, i)
        finally:
            lab.stop()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, help="local JSONL, otherwise run development grid")
    parser.add_argument("--reps", type=int, default=4)
    args = parser.parse_args()
    cases = (
        [json.loads(line) for line in args.cases.read_text(encoding="utf-8-sig").splitlines()]
        if args.cases
        else development(args.reps)
    )
    async for result in run(cases):
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
