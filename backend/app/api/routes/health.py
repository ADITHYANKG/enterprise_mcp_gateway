"""Liveness and readiness probes. Unauthenticated; they reveal no detail beyond up/down."""

from typing import Literal

from fastapi import APIRouter, Response, status
from pydantic import BaseModel

from app import __version__
from app.api.deps import ContainerDep
from app.core.logging import get_logger

router = APIRouter(prefix="/health", tags=["health"])
logger = get_logger(__name__)


class LivenessResponse(BaseModel):
    status: Literal["ok"] = "ok"
    version: str


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    checks: dict[str, Literal["ok", "failed"]]


@router.get("/live", response_model=LivenessResponse)
async def liveness() -> LivenessResponse:
    """Process is up and the event loop is responsive. Checks no dependencies."""
    return LivenessResponse(version=__version__)


@router.get("/ready", response_model=ReadinessResponse)
async def readiness(container: ContainerDep, response: Response) -> ReadinessResponse:
    """Dependencies needed to serve traffic are reachable.

    MCP servers are deliberately not part of readiness: one unreachable
    upstream must not take the whole gateway out of rotation.
    """
    checks: dict[str, Literal["ok", "failed"]] = {}
    for name, probe in (
        ("database", container.db.ping),
        ("rate_limiter", container.rate_limiter.ping),
    ):
        try:
            await probe()
            checks[name] = "ok"
        except Exception as exc:
            # Detail goes to the log, not to an unauthenticated caller.
            logger.error("readiness_check_failed", check=name, error=str(exc))
            checks[name] = "failed"
    ready = all(value == "ok" for value in checks.values())
    if not ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadinessResponse(status="ready" if ready else "not_ready", checks=checks)
