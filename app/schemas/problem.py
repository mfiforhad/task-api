from typing import Any

from pydantic import BaseModel, Field


class ProblemDetail(BaseModel):
    type: str = Field(description="URI identifying the problem type.")
    title: str
    status: int
    detail: str
    instance: str
    code: str
    request_id: str
    errors: list[dict[str, Any]] | None = None
