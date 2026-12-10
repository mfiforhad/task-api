from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import Cache
from app.core.config import Settings
from app.core.email import render_email, send_email
from app.models import Job


async def run_email_job(
    job: Job, db: AsyncSession, settings: Settings, cache: Cache | None = None
) -> dict:
    payload: dict[str, Any] = job.payload or {}
    to = str(payload.get("to") or "")
    subject = str(payload.get("subject") or "")
    template = str(payload.get("template") or "action")
    context = payload.get("context") or {}
    if not to or not subject:
        raise ValueError("email job requires to and subject")
    text, html = render_email(template, context)
    send_email(settings, to, subject, text, html)
    return {"sent": True, "to": to}
