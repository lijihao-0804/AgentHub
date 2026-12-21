"""Default-deny ingress for the dedicated, root-mounted Coach deployment."""

import os
from uuid import UUID, uuid4

from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from packages.core.errors.handlers import error_response

_CONVERSATIONS = "/api/v1/coach/conversations/"


def _valid_id(value: str) -> bool:
    if len(value) != 36 or not value.isascii():
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return bool(parsed.int) and str(parsed) == value.lower()


class CoachBoundary:
    """Limit reachable routes. Authentication remains mandatory inside each protected route."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.allowed = {
            ("GET", "/api/v1/health"),
            ("GET", "/api/v1/ready"),
            ("POST", "/api/v1/auth/login"),
        }
        workspace = os.getenv("AGENTHUB_COACH_WORKSPACE_ID", "")
        version = os.getenv("AGENTHUB_COACH_LEGACY_VERSION_ID", "")
        if _valid_id(workspace) and _valid_id(version):
            path = f"/api/v1/workspaces/{workspace}/agent-versions/{version}/runs"
            self.allowed.add(("POST", path))

    def _allowed(self, scope: Scope) -> bool:
        path = scope["path"]
        # Reject mount rewriting and encoded aliases before Starlette resolves the route.
        if scope.get("root_path") or not path.isascii() or scope.get("raw_path") != path.encode():
            return False
        method = scope["method"]
        if (method, path) in self.allowed:
            return True
        if not path.startswith(_CONVERSATIONS):
            return False
        conversation_id, *tail = path[len(_CONVERSATIONS) :].split("/", 4)
        if not _valid_id(conversation_id):
            return False
        match method, tail:
            case (("PUT" | "DELETE"), []):
                return True
            case "POST", ["turns", "stream"] | ["proposals"]:
                return True
            case "GET", ["runs", run_id] | ["runs", run_id, "stream"]:
                return _valid_id(run_id)
            case "POST", ["runs", run_id, "cancel"]:
                return _valid_id(run_id)
            case _:
                return False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan" or (scope["type"] == "http" and self._allowed(scope)):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            if "websocket.http.response" not in scope.get("extensions", {}):
                await send({"type": "websocket.close", "code": 1008})
                return
        elif scope["type"] != "http":
            return

        # This boundary can run outside RequestIdMiddleware. Never echo inbound headers.
        existing_id = scope.get("state", {}).get("request_id")
        request_id = existing_id or str(uuid4())
        request = Request({"type": "http", "state": {"request_id": request_id}})
        response = error_response(
            request,
            "NOT_FOUND",
            "The requested resource was not found.",
            404,
            headers=None if existing_id else {"X-Request-ID": request_id},
        )
        await response(scope, receive, send)
