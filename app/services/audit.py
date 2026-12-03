from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditLog


def record_audit(
    db: AsyncSession,
    *,
    action: str,
    outcome: str,
    user_id: Any = None,
    request: Request | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    ip = None
    user_agent = None
    request_id = None
    if request is not None:
        ip = request.client.host if request.client else None
        user_agent = request.headers.get("user-agent")
        if user_agent is not None:
            user_agent = user_agent[:255]
        request_id = getattr(request.state, "request_id", None)

    db.add(
        AuditLog(
            user_id=user_id,
            action=action,
            outcome=outcome,
            request_id=request_id,
            ip=ip,
            user_agent=user_agent,
            detail=detail,
        )
    )
