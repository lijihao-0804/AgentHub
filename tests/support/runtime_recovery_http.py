"""Loopback fixture for approval recovery against a durable receipt endpoint."""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import unquote
from uuid import uuid4

import httpx
import httpx2

from packages.approvals.receipt_connector import HttpReceiptConnector
from packages.mcp.client import _PinnedAsyncHTTPTransport


class RuntimeTicketServer:
    def __init__(self, database):
        self.database = database
        self.lock = threading.Lock()
        self.capability = "T1"
        self.drop_reply = False
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute(
                "CREATE TABLE tickets (ref TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, "
                "logical_action_id TEXT NOT NULL, request_key TEXT NOT NULL)"
            )

    def start(self):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def send_json(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/reset":
                    with fixture.lock, closing(sqlite3.connect(fixture.database)) as db, db:
                        db.execute("DELETE FROM tickets")
                        fixture.capability = data["capability"]
                        fixture.drop_reply = False
                    self.send_json(200, {"ok": True})
                elif self.path == "/faults" and data.get("fault") == "F3":
                    with fixture.lock:
                        fixture.drop_reply = True
                    self.send_json(200, {"ok": True})
                elif self.path == "/tickets":
                    ref, drop = fixture.write(
                        data["workspace_id"], data["logical_action_id"], data["request_key"]
                    )
                    if drop:
                        self.close_connection = True
                        self.connection.shutdown(socket.SHUT_WR)
                    else:
                        self.send_json(200, {"ok": True, "ticket_ref": ref})
                else:
                    self.send_json(404, {})

            def do_GET(self):
                with fixture.lock, closing(sqlite3.connect(fixture.database)) as db:
                    if self.path == "/audit":
                        count = db.execute("SELECT count(*) FROM tickets").fetchone()[0]
                        self.send_json(200, {"ticket_count": count})
                    elif self.path.startswith("/receipts/") and fixture.capability != "T3":
                        key = unquote(self.path.removeprefix("/receipts/"))
                        ticket = fixture.lookup(
                            db,
                            self.headers.get("X-AgentHub-Workspace-Id"),
                            self.headers.get("X-AgentHub-Logical-Action-Id"),
                            key,
                        )
                        if ticket:
                            ref, workspace, action, request_key = ticket
                            self.send_json(
                                200,
                                {
                                    "workspace_id": workspace,
                                    "logical_action_id": action,
                                    "idempotency_key": request_key,
                                    "found": True,
                                    "status": "SUCCEEDED",
                                    "receipt": {"ticket_ref": ref},
                                },
                            )
                        else:
                            self.send_json(404, {})
                    else:
                        self.send_json(403, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    @contextmanager
    def receipt_reader(self):
        """Route only this fixture's receipt GET to its own ephemeral HTTP server."""
        origin = "https://tickets.example.invalid"
        statuses = []

        async def send(_transport, request):
            if request.method != "GET" or not str(request.url).startswith(origin + "/receipts/"):
                raise ValueError("Unexpected fixture request")
            headers = {
                name: request.headers[name]
                for name in ("X-AgentHub-Workspace-Id", "X-AgentHub-Logical-Action-Id")
            }
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
                response = await client.get(self.url + request.url.path, headers=headers)
            statuses.append(response.status_code)
            return httpx2.Response(
                response.status_code,
                headers=response.headers.raw,
                stream=httpx2.ByteStream(response.content),
            )

        # Exercise the real connector's request, parsing and evidence checks.
        # The synthetic server provides no public HTTPS endpoint or TLS certificate.
        with patch.object(_PinnedAsyncHTTPTransport, "handle_async_request", send):
            yield HttpReceiptConnector(origin), statuses

    @staticmethod
    def lookup(db, workspace, action, key):
        return db.execute(
            "SELECT ref, workspace_id, logical_action_id, request_key FROM tickets "
            "WHERE workspace_id = ? AND logical_action_id = ? AND request_key = ?",
            (workspace, action, key),
        ).fetchone()

    def write(self, workspace, action, key):
        with self.lock, closing(sqlite3.connect(self.database)) as db, db:
            ticket = self.lookup(db, workspace, action, key) if self.capability == "T1" else None
            if ticket:
                ref = ticket[0]
            else:
                ref = f"T-{uuid4().hex}"
                db.execute("INSERT INTO tickets VALUES (?, ?, ?, ?)", (ref, workspace, action, key))
            drop, self.drop_reply = self.drop_reply, False
            return ref, drop

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
