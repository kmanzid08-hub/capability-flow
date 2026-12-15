"""Read-only backfill status for the repository's bounded maintenance workflow."""
from __future__ import annotations

import asyncio
import logging

import jwt
from fastapi import APIRouter, Header, HTTPException
from sqlalchemy import text

from app.core.opportunity_config import get_opportunity_intelligence_settings
from app.db.session import AsyncSessionLocal

router = APIRouter()
logger = logging.getLogger(__name__)
ISSUER = "https://token.actions.githubusercontent.com"
AUDIENCE = "capability-flow-embedding-maintenance"
EXPECTED = {
    "repository": "kmanzid08-hub/capability-flow",
    "repository_id": "1341263036",
    "repository_owner_id": "223117461",
    "ref": "refs/heads/main",
    "workflow_ref": (
        "kmanzid08-hub/capability-flow/"
        ".github/workflows/finish-embedding-backfill.yml@refs/heads/main"
    ),
}
EVENTS = {"push", "workflow_dispatch"}
_JWKS = jwt.PyJWKClient(f"{ISSUER}/.well-known/jwks", timeout=5)


def _trusted_claims(claims: dict[str, object]) -> bool:
    return all(claims.get(k) == v for k, v in EXPECTED.items()) and (
        isinstance(claims.get("event_name"), str)
        and claims["event_name"] in EVENTS
    )


def verify_maintenance_token(token: str) -> bool:
    """Fail closed: use unsigned claims only to reject, never to authorize."""
    if not token or len(token) > 16384:
        return False
    try:
        if jwt.get_unverified_header(token).get("alg") != "RS256":
            return False
        unverified = jwt.decode(token, options={"verify_signature": False})
        if not _trusted_claims(unverified):
            return False
        key = _JWKS.get_signing_key_from_jwt(token).key
        verified = jwt.decode(
            token, key, algorithms=["RS256"], audience=AUDIENCE, issuer=ISSUER,
            options={"require": ["exp", "iat", "nbf", "iss", "aud", "sub"]},
        )
        return _trusted_claims(verified)
    except (jwt.PyJWTError, ValueError, TypeError, OSError):
        return False


@router.get("/internal/embedding-maintenance", include_in_schema=False)
async def embedding_maintenance(
    authorization: str = Header(default=""),
) -> dict[str, int | str]:
    config = get_opportunity_intelligence_settings()
    if not config.rag_maintenance_enabled:
        raise HTTPException(404, "Not found")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not await asyncio.to_thread(
        verify_maintenance_token, token,
    ):
        raise HTTPException(401, "Unauthorized")
    if not config.independent_backfill_enabled or config.rag_embedding_provider != "self_hosted":
        raise HTTPException(503, "Free embedding backfill is not enabled")
    model = f"{config.rag_embedding_provider}:{config.rag_embedding_model}"
    async with AsyncSessionLocal() as session:
        if session.bind is None or session.bind.dialect.name != "postgresql":
            raise HTTPException(503, "PostgreSQL unavailable")
        row = (await session.execute(text(
            "SELECT count(*) AS total, count(*) FILTER "
            "(WHERE e.embedding IS NOT NULL AND e.embedding_model=:model) AS indexed "
            "FROM consultant_evidence_index e "
            "JOIN people p ON p.id=e.person_id AND p.organization_id=e.organization_id "
            "JOIN organizations o ON o.id=e.organization_id "
            "WHERE p.profile_status != 'ARCHIVED' AND o.status='ACTIVE'"
        ), {"model": model})).one()
    total, indexed = int(row.total), int(row.indexed)
    pending = total - indexed
    logger.info("Bounded embedding maintenance: indexed=%s total=%s pending=%s",
                indexed, total, pending)
    return {
        "status": "complete" if pending == 0 else "pending",
        "total": total, "indexed": indexed, "pending": pending,
    }
