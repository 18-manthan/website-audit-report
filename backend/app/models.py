from __future__ import annotations

from pydantic import BaseModel, Field, HttpUrl


class AuditRequest(BaseModel):
    url: HttpUrl
    depth: int = Field(default=10, ge=1, le=50, description="Max pages to sample")
    include_screenshots: bool = False


class AuditStartResponse(BaseModel):
    job_id: str


class AuditStatusResponse(BaseModel):
    job_id: str
    status: str
    progress: str | None = None
    result: dict | None = None
    error: str | None = None

