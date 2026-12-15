"""Read-only status of the local GitLab delivery check service."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

STATUS_SOCKET = Path("/run/taskonaut-checks/status.sock")
STATUS_TIMEOUT = 2.0

CheckState = Literal["running", "passed", "failed"]
JobState = Literal["queued", "running", "passed", "failed", "canceled", "timeout"]

_CHECK_NAME = r"^[\w ().-]{1,64}$"
_SESSION_ID = r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$"
_BASE_SHA = r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$"


class DeliveryCheck(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    name: str = Field(max_length=64, pattern=_CHECK_NAME)
    state: CheckState


class DeliveryCheckJob(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    session_id: str = Field(pattern=_SESSION_ID)
    can_open_session: bool = False
    project_id: str
    base_sha: str = Field(pattern=_BASE_SHA)
    state: JobState
    checks: list[DeliveryCheck] = Field(default_factory=list, max_length=16)
    created_at: str


class DeliveryCheckStatus(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    configured: bool = False
    capacity: int = 0
    jobs: list[DeliveryCheckJob] = Field(default_factory=list)


async def fetch_delivery_check_status() -> DeliveryCheckStatus:
    """Read the local check service status through its UDS socket."""
    if not STATUS_SOCKET.exists():
        return DeliveryCheckStatus()
    transport = httpx.AsyncHTTPTransport(uds=str(STATUS_SOCKET))
    try:
        async with httpx.AsyncClient(transport=transport, timeout=STATUS_TIMEOUT) as client:
            response = await client.get("http://localhost/status")
        response.raise_for_status()
        return DeliveryCheckStatus.model_validate({"configured": True, **response.json()})
    except (httpx.HTTPError, ValueError, TypeError) as error:
        raise HTTPException(502, "The local check service did not answer.") from error
