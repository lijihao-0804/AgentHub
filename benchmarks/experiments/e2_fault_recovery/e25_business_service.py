"""E2.5 persistent mock after-sales HTTP service (isolated business DB, real SQLite).

This is the persistent replacement for the in-memory ``mock_aftersales`` used by the
old Stage-1 lookup simulator.  Tickets, receipts, capability level and the audit log
live in a local SQLite database so a Worker restart / kill does not lose them.

Endpoints (same six-contract family as mock_aftersales):
  POST /reset                 {capability: T1|T2|T3}   reset the business DB
  POST /faults                {fault: F3|F5|F6|F7}     arm one fault for next write
  POST /tickets               {customer_ref, subject, request_key}
  GET  /tickets?customer_ref=...                       read state (T1/T2 only)
  GET  /receipts/{request_key}                        read receipt (T1/T2 only)
  GET  /audit                                         independent audit (controller only)

Capability contract (frozen):
  T1: idempotent by request_key + receipt query
  T2: no idempotency + receipt query
  T3: neither; read/status endpoints return 403 -> strategy E cannot get a receipt.
"""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse


class E25BusinessState:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._init()

    def _init(self) -> None:
        with self._lock:
            c = self._conn
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS e25_tickets(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_ref TEXT NOT NULL,
                    customer_ref TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    request_key TEXT,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS e25_receipts(
                    request_key TEXT PRIMARY KEY,
                    ticket_ref TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS e25_audit(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    at REAL NOT NULL,
                    action TEXT NOT NULL,
                    request_key TEXT,
                    detail TEXT
                );
                CREATE TABLE IF NOT EXISTS e25_meta(
                    k TEXT PRIMARY KEY, v TEXT
                );
                """
            )
            c.commit()

    def _meta_get(self, k: str, default: str = "") -> str:
        row = self._conn.execute("SELECT v FROM e25_meta WHERE k=?", (k,)).fetchone()
        return default if row is None else str(row[0])

    def _meta_set(self, k: str, v: str) -> None:
        self._conn.execute(
            "INSERT INTO e25_meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v)  # noqa: E501
        )

    def _audit(self, action: str, request_key: str | None = None, detail: str = "") -> None:
        self._conn.execute(
            "INSERT INTO e25_audit(at,action,request_key,detail) VALUES(?,?,?,?)",
            (time.time(), action, request_key, detail),
        )

    def reset(self, capability: str = "T1") -> dict[str, Any]:
        if capability not in {"T1", "T2", "T3"}:
            raise ValueError("bad capability")
        with self._lock:
            c = self._conn
            c.execute("DELETE FROM e25_tickets")
            c.execute("DELETE FROM e25_receipts")
            c.execute("DELETE FROM e25_audit")
            c.execute("DELETE FROM e25_meta")
            self._meta_set("capability", capability)
            self._meta_set("pending_fault", "")
            c.commit()
            return {"ok": True, "capability": capability}

    def set_fault(self, fault: str | None) -> dict[str, Any]:
        if fault and fault not in {"F3", "F5", "F6", "F7"}:
            raise ValueError("bad fault")
        with self._lock:
            self._meta_set("pending_fault", fault or "")
            self._conn.commit()
            return {"ok": True, "fault": fault}

    def post_ticket(self, body: dict[str, Any]) -> dict[str, Any]:
        customer_ref = str(body.get("customer_ref") or "")
        subject = str(body.get("subject") or "")
        key = body.get("request_key") or body.get("idempotency_key")
        key = None if key in (None, "") else str(key)
        with self._lock:
            capability = self._meta_get("capability", "T1")
            fault = self._meta_get("pending_fault", "")
            # T1 idempotent replay: same key returns the existing ticket, no new write.
            if capability == "T1" and key is not None:
                row = self._conn.execute(
                    "SELECT ticket_ref FROM e25_receipts WHERE request_key=?", (key,)
                ).fetchone()
                if row is not None:
                    self._audit("IDEMPOTENT_REPLAY", key)
                    self._conn.commit()
                    return {"ok": True, "ticket_ref": row[0], "idempotent_replay": True,
                            "status": "SUCCEEDED"}
            # New write.
            cur = self._conn.execute(
                "INSERT INTO e25_tickets(ticket_ref,customer_ref,subject,request_key,created_at) "
                "VALUES(?,?,?,?,?)",
                ("TMP", customer_ref, subject, key, time.time()),
            )
            ticket_id = cur.lastrowid
            ticket_ref = f"E25-{ticket_id:06d}"
            self._conn.execute("UPDATE e25_tickets SET ticket_ref=? WHERE id=?", (ticket_ref, ticket_id))  # noqa: E501
            if capability in ("T1", "T2") and key is not None:
                self._conn.execute(
                    "INSERT OR REPLACE INTO e25_receipts(request_key,ticket_ref,status,created_at) "
                    "VALUES(?,?,?,?)",
                    (key, ticket_ref, "SUCCEEDED", time.time()),
                )
            self._audit("TICKET_CREATED", key, ticket_ref)
            self._meta_set("pending_fault", "")
            if fault == "F3":
                self._audit("FAULT_F3_COMMITTED_RESPONSE_DROPPED", key, ticket_ref)
            elif fault == "F5":
                self._audit("FAULT_F5_WORKER_INTERRUPTED", key, ticket_ref)
            self._conn.commit()
            resp: dict[str, Any] = {"ok": True, "ticket_ref": ticket_ref,
                                    "status": "SUCCEEDED", "idempotent_replay": False}
            if fault == "F3":
                resp["_drop_connection"] = True
            return resp

    def get_tickets(self, customer_ref: str) -> list[dict[str, Any]]:
        with self._lock:
            capability = self._meta_get("capability", "T1")
            if capability == "T3":
                return None  # caller maps to 403
            rows = self._conn.execute(
                "SELECT ticket_ref,customer_ref,subject,request_key,created_at "
                "FROM e25_tickets WHERE customer_ref=? ORDER BY id", (customer_ref,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_receipt(self, key: str) -> dict[str, Any]:
        with self._lock:
            capability = self._meta_get("capability", "T1")
            if capability == "T3":
                return {"ok": False, "error": "RECEIPT_QUERY_UNSUPPORTED",
                        "found": False, "status": "UNKNOWN", "receipt": None}
            row = self._conn.execute(
                "SELECT request_key,ticket_ref,status FROM e25_receipts WHERE request_key=?", (key,)
            ).fetchone()
            if row is None:
                return {"ok": False, "error": "RECEIPT_NOT_FOUND",
                        "found": False, "status": "NOT_FOUND", "receipt": None}
            detail = dict(row)
            return {"ok": True, "found": True, "status": "SUCCEEDED",
                    "receipt": detail, "receipt_detail": detail}

    def audit(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq,at,action,request_key,detail FROM e25_audit ORDER BY seq"
            ).fetchall()
            return {
                "capability": self._meta_get("capability", "T1"),
                "tickets": [dict(r) for r in self._conn.execute("SELECT * FROM e25_tickets ORDER BY id")],  # noqa: E501
                "audit": [dict(r) for r in rows],
                "ticket_count": self._conn.execute("SELECT count(*) FROM e25_tickets").fetchone()[0],  # noqa: E501
                "receipt_count": self._conn.execute("SELECT count(*) FROM e25_receipts").fetchone()[0],  # noqa: E501
            }

    def ticket_count(self, customer_ref: str | None = None) -> int:
        with self._lock:
            if customer_ref is None:
                return self._conn.execute("SELECT count(*) FROM e25_tickets").fetchone()[0]
            return self._conn.execute(
                "SELECT count(*) FROM e25_tickets WHERE customer_ref=?", (customer_ref,)
            ).fetchone()[0]


class _Handler(BaseHTTPRequestHandler):
    server_version = "E25Aftersales/1.0"

    def log_message(self, *args: Any) -> None:  # noqa: D102
        return

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return {}

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        state: E25BusinessState = self.server.state  # type: ignore[attr-defined]
        body = self._body()
        try:
            if path == "/reset":
                self._send(200, state.reset(str(body.get("capability") or "T1")))
            elif path == "/faults":
                self._send(200, state.set_fault(body.get("fault")))
            elif path == "/tickets":
                result = state.post_ticket(body)
                if result.pop("_drop_connection", False):
                    # Commit is already durable on disk.  Close the real TCP connection
                    # before writing any response bytes: the client observes a lost reply.
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                        self.connection.close()
                    except OSError:
                        pass
                    self.close_connection = True
                    return
                self._send(200, result)
            else:
                self._send(404, {"ok": False, "error": "NOT_FOUND"})
        except ValueError as error:
            self._send(400, {"ok": False, "error": str(error)})

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        state: E25BusinessState = self.server.state  # type: ignore[attr-defined]
        if path == "/tickets":
            query = parse_qs(parsed.query)
            rows = state.get_tickets((query.get("customer_ref") or [""])[0])
            if rows is None:
                self._send(403, {"ok": False, "error": "READ_QUERY_UNSUPPORTED"})
            else:
                self._send(200, {"ok": True, "tickets": rows})
        elif path.startswith("/receipts/"):
            self._send(200, state.get_receipt(path.split("/receipts/", 1)[1]))
        elif path == "/audit":
            self._send(200, {"ok": True, **state.audit()})
        else:
            self._send(404, {"ok": False, "error": "NOT_FOUND"})


class E25BusinessServer:
    def __init__(self, db_path: str | Path, host: str = "127.0.0.1", port: int = 0) -> None:
        self.state = E25BusinessState(db_path)
        self._httpd = ThreadingHTTPServer((host, port), _Handler)
        self._httpd.state = self.state  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> E25BusinessServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def start_server(db_path: str | Path) -> E25BusinessServer:
    return E25BusinessServer(db_path).start()


__all__ = ["E25BusinessState", "E25BusinessServer", "start_server"]
