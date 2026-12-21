"""Opt-in ASGI boundaries and authenticated infrastructure scrape route."""

from __future__ import annotations

import secrets

from fastapi import FastAPI, Request, Response
from opentelemetry.trace import SpanKind
from prometheus_client import CONTENT_TYPE_LATEST
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from packages.observability.instrumentation import configured_telemetry, install_publisher


class TelemetryMiddleware:
    def __init__(self, app: ASGIApp, settings):
        self.app = app
        self.settings = settings
        self.runtime = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "lifespan":
            self.runtime = configured_telemetry(self.settings)
            try:
                await self.app(scope, receive, send)
            finally:
                if self.runtime:
                    self.runtime.close()
                    self.runtime = None
            return
        if scope["type"] != "http" or not self.runtime:
            await self.app(scope, receive, send)
            return
        if scope["path"] == "/metrics":
            scope["agenthub.telemetry"] = self.runtime
            await self.app(scope, receive, send)
            return

        outcome = "error"

        async def observe(message):
            nonlocal outcome
            if message["type"] == "http.response.start" and message["status"] < 400:
                outcome = "ok"
            await send(message)

        with self.runtime.root("api.request", Headers(scope=scope), SpanKind.SERVER) as operation:
            await self.app(scope, receive, observe)
            operation.finish(outcome)


def install_observability(app: FastAPI, settings) -> None:
    enabled = getattr(settings, "prometheus_enabled", False)
    endpoint = getattr(settings, "otlp_traces_endpoint", "")
    if not enabled and not endpoint:
        return
    if endpoint:
        install_publisher()
    app.add_middleware(TelemetryMiddleware, settings=settings)
    token = getattr(settings, "prometheus_bearer_token", None)
    if not enabled or not token or not token.get_secret_value().strip():
        return
    expected = b"Bearer " + token.get_secret_value().encode("utf-8")

    @app.get("/metrics", include_in_schema=False)
    def metrics(request: Request):
        supplied = request.headers.get("authorization", "").encode("latin-1")
        if not secrets.compare_digest(supplied, expected):
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        runtime = request.scope.get("agenthub.telemetry")
        if runtime is None:
            return Response(status_code=503)
        return Response(
            runtime.scrape(),
            headers={"Content-Type": CONTENT_TYPE_LATEST, "Cache-Control": "no-store"},
        )
