import asyncio
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import cast

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.models import Attachment
from app.services.reconciliation import reconcile_storage

PNG = b"\x89PNG\r\n\x1a\n" + b"payload"


def test_reconcile_deletes_old_orphans_and_marks_missing(
    client: TestClient,
) -> None:
    app = cast(FastAPI, client.app)
    storage = app.state.storage
    uploaded = client.post(
        "/api/v1/attachments",
        files={"file": ("picture.png", PNG, "image/png")},
    )
    assert uploaded.status_code == 201, uploaded.text
    attachment_id = uploaded.json()["id"]
    keys = asyncio.run(storage.list_keys())
    assert len(keys) == 1
    tracked = storage.path_for(keys[0])
    tracked.unlink()

    orphan = storage.root / "orphan.bin"
    recent = storage.root / "recent.bin"
    orphan.write_bytes(b"orphan")
    recent.write_bytes(b"recent")
    old = time.time() - 3600
    os.utime(orphan, (old, old))
    pending_key = "pending/expired.png"
    pending = storage.root / pending_key
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_bytes(PNG)

    async def seed_pending() -> uuid.UUID:
        async with app.state.session_factory() as db:
            attachment = await db.get(Attachment, attachment_id)
            assert attachment is not None
            row = Attachment(
                owner_id=attachment.owner_id,
                original_name="pending.png",
                content_type="image/png",
                size_bytes=len(PNG),
                storage_key=pending_key,
                checksum_sha256="",
                status="pending",
                created_at=datetime.now(UTC) - timedelta(hours=2),
            )
            db.add(row)
            await db.commit()
            await db.refresh(row)
            return row.id

    pending_id = asyncio.run(seed_pending())

    async def run() -> dict[str, int]:
        async with app.state.session_factory() as db:
            result = await reconcile_storage(
                db, storage, older_than_seconds=60
            )
            attachment = await db.get(Attachment, attachment_id)
            assert attachment is not None
            assert attachment.status == "missing"
            expired = await db.get(Attachment, pending_id)
            assert expired is not None
            assert expired.status == "expired"
            return result

    result = asyncio.run(run())
    assert result["orphaned"] == 1
    assert result["missing"] == 1
    assert result["expired"] == 1
    assert not pending.exists()
    assert not orphan.exists()
    assert recent.exists()
    assert tracked.exists() is False
