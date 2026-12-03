from pydantic import BaseModel


class ServiceStatus(BaseModel):
    name: str
    ok: bool
    status_code: int | None = None
    latency_ms: float
    error: str | None = None
