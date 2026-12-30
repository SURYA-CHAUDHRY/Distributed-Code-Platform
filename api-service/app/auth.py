"""API-key authentication and per-user submission rate limiting.

Auth is optional when no keys are configured (local development), which
keeps the anonymous demo working. In production set API_KEYS (and
REQUIRE_HTTPS=true): every submission is then authenticated, attributed
to a user id, and rate-limited per user. Unauthenticated deployments
fall back to per-IP limiting so the open endpoint is still throttled.
"""

import hashlib
import hmac
import logging
from dataclasses import dataclass
from typing import Optional

from fastapi import Depends, HTTPException, Request

from app.config import settings
from app.ratelimit import RateLimitExceeded, submission_limiter

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Identity:
    user_id: Optional[str]
    client_ip: str

    @property
    def rate_limit_key(self) -> str:
        if self.user_id:
            return f"user:{self.user_id}"
        return f"ip:{self.client_ip}"


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        # nginx appends the real client; first hop is the original client.
        return forwarded.split(",")[0].strip()
    if request.client:
        return request.client.host
    return "unknown"


def _presented_key(request: Request) -> str:
    header_key = request.headers.get("x-api-key", "").strip()
    if header_key:
        return header_key
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _enforce_https(request: Request) -> None:
    if not settings.require_https:
        return
    proto = request.headers.get("x-forwarded-proto", "").strip().lower()
    if not proto:
        proto = request.url.scheme.lower()
    if proto != "https":
        raise HTTPException(
            status_code=403,
            detail="HTTPS is required for authenticated requests",
        )


async def get_identity(request: Request) -> Identity:
    _enforce_https(request)
    ip = client_ip(request)
    configured = settings.configured_api_keys
    if not configured:
        return Identity(user_id=None, client_ip=ip)

    presented = _presented_key(request)
    if presented:
        digest = hashlib.sha256(presented.encode()).hexdigest()
        for key, user_id in configured.items():
            if hmac.compare_digest(
                hashlib.sha256(key.encode()).hexdigest(), digest
            ):
                return Identity(user_id=user_id, client_ip=ip)
    raise HTTPException(
        status_code=401,
        detail="Missing or invalid API key",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def enforce_submission_limits(
    request: Request,
    identity: Identity = Depends(get_identity),
) -> Identity:
    try:
        submission_limiter.check(
            identity.rate_limit_key,
            limit=settings.submission_rate_limit_per_minute,
        )
    except RateLimitExceeded as exc:
        raise HTTPException(
            status_code=429,
            detail="Submission rate limit exceeded; try again later",
            headers={"Retry-After": str(exc.retry_after_sec)},
        ) from exc
    return identity
