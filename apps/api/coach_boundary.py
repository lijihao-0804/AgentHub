"""Default-deny ingress for the dedicated, root-mounted Coach deployment."""

import os
from asyncio import Event
from uuid import UUID, uuid4

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from apps.api.coach_revocation import DeliveryWindow, allowed, revoke_subscribers
from apps.api.error_handlers import error_response
from packages.threads.coach_binding import notify_on_revoke

_CONVERSATIONS = "/api/v1/coach/conversations/"


def _valid_id(value: str) -> bool:
    if len(value) != 36 or not value.isascii():
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return bool(parsed.int) and str(parsed) == value.lower()


def voice_conversation(scope: Scope) -> UUID | None:
    """Only the server relay may upgrade this exact, unmounted path."""
    path = scope.get("path", "")
    if (
        scope["type"] != "websocket"
        or os.getenv("AGENTHUB_VOICE_ENABLED") != "1"
        or scope.get("root_path")
        or scope.get("query_string")
        or not path.startswith(_CONVERSATIONS)
        or not path.isascii()
        or scope.get("raw_path") != path.encode()
        or any(k.lower() in (b"origin", b"cookie") for k, _ in scope.get("headers", ()))
    ):
        return None
    conversation, _, tail = path[len(_CONVERSATIONS) :].partition("/")
    if tail != "voice" or not _valid_id(conversation):
        return None
    return UUID(conversation)


class CoachBoundary:
    """Limit reachable routes. Authentication remains mandatory inside each protected route."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._pending: dict[UUID, set[Event]] = {}
        self.allowed = {
            ("GET", "/api/v1/health"),
            ("GET", "/api/v1/ready"),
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
        if (method, path) == ("POST", "/api/v1/coach/intent/plan"):
            return not scope.get("query_string") and not any(
                name.lower() in (b"origin", b"cookie") for name, _ in scope["headers"]
            )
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
            case "POST", ["turns", "stream" | "resolve"] | ["proposals"]:
                return True
            case "POST", ["repository-choice"]:
                return not scope.get("query_string") and not any(
                    name.lower() in (b"origin", b"cookie") for name, _ in scope["headers"]
                )
            case "GET", ["runs", run_id] | ["runs", run_id, "stream"]:
                return _valid_id(run_id)
            case "POST", ["runs", run_id, "cancel"]:
                return _valid_id(run_id)
            case _:
                return False

    async def _conversation(self, scope: Scope, receive: Receive, send: Send) -> None:
        # One dedicated workspace per process. A committed DELETE can race
        # a Run read after its binding check, before it hands off the result.
        conversation = UUID(scope["path"][len(_CONVERSATIONS) :].split("/", 1)[0])
        pending = self._pending.setdefault(conversation, set())
        revoked = Event()
        scope["agenthub.coach.stop"] = revoked
        pending.add(revoked)
        if scope["method"] == "DELETE":
            scope["agenthub.coach.pending"] = pending
        denied = False
        protected = False
        deltas = DeliveryWindow()

        async def deliver(message: Message) -> None:
            nonlocal denied, protected
            if denied:
                return
            check = scope.get("agenthub.coach.check")
            if protected and message["type"] == "http.response.body" and message.get("body"):
                # Only consecutive model deltas on this subscribed SSE response
                # share a short read window. JSON, first body after headers,
                # transitions and terminal frames always consult durable state.
                if check is not None:
                    await deltas.verify(
                        check,
                        revoked,
                        continuous=scope["path"].endswith("/stream")
                        and message["body"].startswith(b"event: message.delta\n"),
                    )
                if revoked.is_set():
                    denied = True
                    await send({"type": "http.response.body", "body": b""})
                    return
            if (
                message["type"] == "http.response.start"
                and scope["method"] != "DELETE"
                and 200 <= message["status"] < 300
            ):
                if check is not None:
                    await allowed(check, revoked)
                elif getattr(getattr(scope.get("app"), "state", None), "dedicated_coach", False):
                    revoked.set()
                if not revoked.is_set():
                    protected = True
                    # A revoked body after headers must still be a legal empty transfer.
                    headers = [
                        (k, v)
                        for k, v in message["headers"]
                        if k.lower() not in (b"content-length", b"cache-control")
                    ]
                    await send({**message, "headers": [*headers, (b"cache-control", b"no-store")]})
                    return
                denied = True
                request_id = scope.get("state", {}).get("request_id") or str(uuid4())
                response = error_response(
                    Request({"type": "http", "state": {"request_id": request_id}}),
                    "THREAD_NOT_FOUND",
                    "The thread was not found.",
                    404,
                    headers={"X-Request-ID": request_id},
                )
                await response(scope, receive, send)
                return
            await send(message)

        try:
            if scope["method"] == "DELETE":
                # Notify at commit even if the route never resumes to finish cancellation.
                with notify_on_revoke(lambda thread: revoke_subscribers(Request(scope), thread)):
                    await self.app(scope, receive, deliver)
            else:
                await self.app(scope, receive, deliver)
        finally:
            pending.discard(revoked)
            if not pending:
                del self._pending[conversation]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http" and self._allowed(scope):
            if scope["path"].startswith(_CONVERSATIONS):
                await self._conversation(scope, receive, send)
            else:
                await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            if voice_conversation(scope) is not None:
                await self.app(scope, receive, send)
                return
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
