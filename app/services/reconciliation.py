from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Attachment
from app.services.storage import Storage


async def reconcile_storage(
    db: AsyncSession,
    storage: Storage,
    *,
    older_than_seconds: int = 3600,
    dry_run: bool = False,
) -> dict[str, int]:
    """Delete old untracked objects and mark tracked objects whose file vanished."""
    keys = set(await storage.list_keys())
    attachments = (await db.scalars(select(Attachment))).all()
    known = {attachment.storage_key for attachment in attachments}
    cutoff = datetime.now(UTC) - timedelta(seconds=older_than_seconds)

    orphaned = 0
    for key in sorted(keys - known):
        if await storage.modified_at(key) >= cutoff:
            continue
        orphaned += 1
        if not dry_run:
            await storage.delete(key)

    missing = 0
    expired = 0
    for attachment in attachments:
        if attachment.status == "pending" and attachment.created_at < cutoff:
            expired += 1
            if not dry_run:
                if attachment.storage_key in keys:
                    await storage.delete(attachment.storage_key)
                attachment.status = "expired"
                attachment.rejected_reason = "Pending upload expired"
                attachment.validated_at = datetime.now(UTC)
            continue
        if attachment.storage_key in keys:
            continue
        if attachment.status in {"ready", "pending"}:
            missing += 1
            if not dry_run:
                attachment.status = "missing"
                attachment.rejected_reason = "Stored object is missing"
                attachment.validated_at = datetime.now(UTC)
    if not dry_run:
        await db.commit()
    return {
        "orphaned": orphaned,
        "missing": missing,
        "expired": expired,
        "known": len(known),
    }
