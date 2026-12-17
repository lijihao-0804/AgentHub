"""E2 lightweight mock after-sales service (test-environment only).

Six HTTP endpoints:
  POST /tickets                 create a ticket (real write)
  GET  /tickets                 read business result
  GET  /receipts/{idempotency_key}   read execution receipt
  POST /faults                  configure a fault injection point
  GET  /audit                   independent audit (real write count / order)
  POST /reset                   reset environment (capability level T1/T2/T3)

Capability levels:
  T1  idempotency + receipt query
  T2  no idempotency + receipt query
  T3  no idempotency + no receipt query

The service is intentionally tiny: an in-process ``MockAftersalesBackend`` plus a
``ThreadingHTTPServer`` wrapper.  Stage-1 simulation calls the backend directly; the
HTTP tests exercise the same contract.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote, urlparse

CAPABILITIES = ("T1", "T2", "T3")
FAULTS = ("F0", "F1", "F2", "F3", "F4", "F5", "F6", "F7", "F8", "F9")


def _capability_flags(capability: str) -> tuple[bool, bool]:
    if capability == "T1":
        return True, True
    if capability == "T2":
        return False, True
    if capability == "T3":
        return False, False
    raise ValueError(f"unknown capability level: {capability}")


class MockAftersalesBackend:
    """In-memory state machine for the mock after-sales service."""

    def __init__(self, capability: str = "T1") -> None:
        self._lock = threading.Lock()
        self.reset(capability=capability)

    def reset(self, *, capability: str = "T1") -> dict[str, Any]:
        capability_idempotent, capability_receipt = _capability_flags(capability)
        with self._lock:
            self.capability = capability
            self.idempotent = capability_idempotent
            self.receipt_query = capability_receipt
            self.tickets: list[dict[str, Any]] = []
            self.receipts: dict[str, dict[str, Any]] = {}
            self.audit: list[dict[str, Any]] = []
            self.pending_fault: str | None = None
            self._next_id = 0
        return {"ok": True, "capability": capability}

    def configure_fault(self, fault: str | None) -> dict[str, Any]:
        if fault is not None and fault not in FAULTS:
            raise ValueError(f"unknown fault: {fault}")
        with self._lock:
            self.pending_fault = fault
        return {"ok": True, "fault": fault}

    # -- real-write endpoint -------------------------------------------------
    def post_ticket(self, body: dict[str, Any]) -> dict[str, Any]:
        idem = str(body.get("idempotency_key") or "")
        subject = str(body.get("subject") or "")
        customer_id = str(body.get("customer_id") or "")
        with self._lock:
            fault = self.pending_fault
            self.pending_fault = None
            if fault == "F1":
                self.audit.append({"action": "DISPATCH_FAILED", "idempotency_key": idem})
                return {"ok": False, "error": "DISPATCH_FAILED", "executed": False}
            if fault == "F2":
                self.audit.append({"action": "EXECUTION_FAILED", "idempotency_key": idem})
                return {"ok": False, "error": "EXECUTION_FAILED", "executed": False}
            if fault == "F4":
                self.audit.append({"action": "WORKER_INTERRUPTED", "idempotency_key": idem})
                return {"ok": False, "error": "WORKER_INTERRUPTED", "executed": False}

            existing = None
            if self.idempotent and idem and idem in self.receipts:
                existing = self.receipts[idem]
            if existing is not None:
                self.audit.append({"action": "IDEMPOTENT_REPLAY", "idempotency_key": idem})
                return {"ok": True, "ticket_id": existing["ticket_id"], "idempotent": True}

            self._next_id += 1
            ticket_id = f"T-{self._next_id:04d}"
            ticket = {"ticket_id": ticket_id, "idempotency_key": idem,
                      "subject": subject, "customer_id": customer_id}
            self.tickets.append(ticket)
            if idem:
                self.receipts[idem] = {"idempotency_key": idem, "status": "SUCCEEDED",
                                       "ticket_id": ticket_id}
            self.audit.append({"action": "TICKET_CREATED", "ticket_id": ticket_id,
                               "idempotency_key": idem})
            if fault in {"F3", "F5"}:
                # committed write, response lost / worker died after the write
                return {"ok": False, "error": "RESPONSE_LOST", "executed": True,
                        "ticket_id": ticket_id}
            return {"ok": True, "ticket_id": ticket_id, "executed": True}

    def get_tickets(self) -> dict[str, Any]:
        with self._lock:
            return {"ok": True, "tickets": [dict(t) for t in self.tickets]}

    def get_receipt(self, idempotency_key: str) -> dict[str, Any]:
        with self._lock:
            if not self.receipt_query:
                return {"ok": False, "error": "RECEIPT_QUERY_UNSUPPORTED"}
            receipt = self.receipts.get(idempotency_key)
            if receipt is None:
                return {"ok": False, "error": "RECEIPT_NOT_FOUND"}
            return {"ok": True, "receipt": dict(receipt)}

    def get_audit(self) -> dict[str, Any]:
        with self._lock:
            return {"ok": True, "audit": [dict(a) for a in self.audit],
                    "ticket_count": len(self.tickets)}


class _Handler(BaseHTTPRequestHandler):
    server_version = "MockAftersales/1.0"

    def log_message(self, *args: Any) -> None:  # noqa: D102 - silence test server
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
        backend: MockAftersalesBackend = self.server.backend  # type: ignore[attr-defined]
        body = self._body()
        try:
            if path == "/reset":
                self._send(200, backend.reset(capability=str(body.get("capability") or "T1")))
            elif path == "/faults":
                self._send(200, backend.configure_fault(body.get("fault")))
            elif path == "/tickets":
                self._send(200, backend.post_ticket(body))
            else:
                self._send(404, {"ok": False, "error": "NOT_FOUND"})
        except ValueError as error:
            self._send(400, {"ok": False, "error": str(error)})

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        backend: MockAftersalesBackend = self.server.backend  # type: ignore[attr-defined]
        if path == "/tickets":
            self._send(200, backend.get_tickets())
        elif path.startswith("/receipts/"):
            self._send(200, backend.get_receipt(unquote(path.split("/receipts/", 1)[1])))
        elif path == "/audit":
            self._send(200, backend.get_audit())
        else:
            self._send(404, {"ok": False, "error": "NOT_FOUND"})


class MockAftersalesServer:
    """Context manager that serves a backend on 127.0.0.1 with an ephemeral port."""

    def __init__(self, capability: str = "T1") -> None:
        self.backend = MockAftersalesBackend(capability)
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.backend = self.backend  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> MockAftersalesServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def start_server(capability: str = "T1") -> MockAftersalesServer:
    return MockAftersalesServer(capability).start()


__all__ = ["MockAftersalesBackend", "MockAftersalesServer", "start_server",
           "CAPABILITIES", "FAULTS"]
