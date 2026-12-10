from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class AttachmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    task_id: UUID | None
    original_name: str
    content_type: str
    size_bytes: int
    status: str
    created_at: datetime
    download_url: str | None = None


class PresignRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(min_length=1, max_length=100)
    size_bytes: int = Field(gt=0)


class PresignedUpload(BaseModel):
    attachment_id: UUID
    key: str
    upload_url: str
    expires_in: int
