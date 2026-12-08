from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class TaskImport(BaseModel):
    owner_id: UUID
    titles: list[str] = Field(min_length=1, max_length=100)


class JobAccepted(BaseModel):
    job_id: UUID
    status: str
    status_url: str


class JobRead(BaseModel):
    id: UUID
    owner_id: UUID | None
    kind: str
    status: str
    total: int
    processed: int
    attempts: int
    max_attempts: int
    error: str | None
    result: dict | None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
