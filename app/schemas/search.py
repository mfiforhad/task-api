from uuid import UUID

from pydantic import BaseModel


class SearchHit(BaseModel):
    id: UUID
    title: str
    status: str
    snippet: str
    rank: float
