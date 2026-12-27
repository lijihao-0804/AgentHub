from __future__ import annotations

import logging
from collections.abc import Mapping

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from packages.core.errors.exceptions import AgentHubError
from packages.core.errors.models import ErrorBody, ErrorEnvelope

logger = logging.getLogger(__name__)


def error_response(
    request: Request,
    code: str,
    message: str,
    status_code: int,
    *,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    request_id = getattr(request.state, "request_id", "unknown")
    payload = ErrorEnvelope(
        error=ErrorBody(code=code, message=message, request_id=request_id)
    ).model_dump()
    return JSONResponse(status_code=status_code, content=payload, headers=headers)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AgentHubError)
    async def handle_agenthub_error(request: Request, exc: AgentHubError) -> JSONResponse:
        return error_response(
            request,
            exc.code,
            exc.message,
            exc.status_code,
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        del exc
        return error_response(request, "VALIDATION_ERROR", "Request validation failed.", 422)

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        messages = {
            404: "The requested resource was not found.",
            405: "The requested method is not allowed.",
        }
        codes = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}
        return error_response(
            request,
            codes.get(exc.status_code, "HTTP_ERROR"),
            messages.get(exc.status_code, "The request could not be completed."),
            exc.status_code,
            headers=exc.headers,
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        logger.error(
            "unhandled_request_error",
            extra={
                "error_code": "INTERNAL_ERROR",
                "exception_type": type(exc).__name__,
                # ServerErrorMiddleware can run after the request context was reset.
                "request_id": getattr(request.state, "request_id", None),
                "trace_id": getattr(request.state, "trace_id", None),
            },
        )
        return error_response(request, "INTERNAL_ERROR", "An unexpected error occurred.", 500)
