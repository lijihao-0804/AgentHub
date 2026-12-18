"""Loopback fixture for approval recovery against a durable receipt endpoint."""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote
from uuid import uuid4


class RuntimeTicketServer:
    def __init__(self, database):
        self.database = database
        self.lock = threading.Lock()
        self.capability = "T1"
        self.drop_reply = False
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("CREATE TABLE tickets (ref TEXT PRIMARY KEY, request_key TEXT)")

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
                    ref, drop = fixture.write(data["request_key"])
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
                        ref = fixture.lookup(db, key)
                        if ref:
                            self.send_json(
                                200,
                                {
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

    @staticmethod
    def lookup(db, key):
        row = db.execute("SELECT ref FROM tickets WHERE request_key = ?", (key,)).fetchone()
        return row[0] if row else None

    def write(self, key):
        with self.lock, closing(sqlite3.connect(self.database)) as db, db:
            ref = self.lookup(db, key) if self.capability == "T1" else None
            if ref is None:
                ref = f"T-{uuid4().hex}"
                db.execute("INSERT INTO tickets VALUES (?, ?)", (ref, key))
            drop, self.drop_reply = self.drop_reply, False
            return ref, drop

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
