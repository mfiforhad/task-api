from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from app.core.logging import request_id_ctx

PROBLEM_CONTENT_TYPE = "application/problem+json"
PROBLEM_BASE = "https://task-api.example/problems/"


def problem_response(
    request: Request,
    *,
    status_code: int,
    title: str,
    detail: str,
    code: str,
    type_uri: str | None = None,
    extensions: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "type": type_uri or f"{PROBLEM_BASE}{code}",
        "title": title,
        "status": status_code,
        "detail": detail,
        "instance": request.url.path,
        "code": code,
        "request_id": getattr(request.state, "request_id", request_id_ctx.get()),
    }
    if extensions:
        body.update(extensions)
    return JSONResponse(
        status_code=status_code,
        content=body,
        media_type=PROBLEM_CONTENT_TYPE,
        headers=headers,
    )
