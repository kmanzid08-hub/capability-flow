"""Independent bounded embedding backfill.

Stored vectors and content hashes are durable checkpoints. One globally locked
batch is attempted at a time, only when foreground AI work is idle. No tender
analysis is required to continue indexing already-synchronized evidence.
"""
from __future__ import annotations

import asyncio
import logging
import uuid

from sqlalchemy import text

from app.core.config import Settings
from app.core.opportunity_config import (
    OpportunityIntelligenceSettings,
    get_opportunity_intelligence_settings,
)
from app.db.session import AsyncSessionLocal
from app.services.ai_provider_health import classify_provider_failure
from app.services.consultant_retrieval import ConsultantEvidenceRetriever

logger = logging.getLogger(__name__)
# Unique application advisory-lock namespace, held for one bounded batch only.
_LOCK_ID = 741039217


def backfill_delay(interval: int, failures: int, max_cooldown: int) -> int:
    if not failures:
        return interval
    multiplier = 1 << min(max(0, failures), 12)
    return min(max_cooldown, max(600, interval * multiplier))


def failure_cooldown(
    config: OpportunityIntelligenceSettings, failures: int, error: Exception,
) -> tuple[str, int]:
    disposition = classify_provider_failure(error)
    base = backfill_delay(
        config.rag_backfill_interval_seconds, failures,
        config.rag_backfill_max_cooldown_seconds,
    )
    # Respect provider-advertised resets rather than repeatedly probing quota.
    if disposition.cooldown_seconds is not None:
        base = max(base, min(86400, int(disposition.cooldown_seconds + 1)))
    return disposition.kind, base


async def backfill_once(
    config: OpportunityIntelligenceSettings, api_key: str,
) -> int:
    """Return actual committed vector updates; zero when idle, busy, or complete."""
    model = f"{config.rag_embedding_provider}:{config.rag_embedding_model}"
    async with AsyncSessionLocal() as lease:
        if lease.bind is None or lease.bind.dialect.name != "postgresql":
            return 0
        locked = await lease.scalar(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": _LOCK_ID},
        )
        if not locked:
            return 0
        busy = await lease.scalar(text(
            "SELECT EXISTS (SELECT 1 FROM ai_jobs "
            "WHERE status='RUNNING' OR (status IN ('QUEUED','RETRYING') "
            "AND available_at<=now()))"
        ))
        if busy:
            return 0
        # Choose the tenant least recently served. Active profiles and tenants only.
        org = await lease.scalar(text(
            "SELECT e.organization_id FROM consultant_evidence_index e "
            "JOIN people p ON p.id=e.person_id AND p.organization_id=e.organization_id "
            "JOIN organizations o ON o.id=e.organization_id "
            "WHERE p.profile_status != 'ARCHIVED' AND o.status='ACTIVE' "
            "GROUP BY e.organization_id "
            "HAVING count(*) FILTER (WHERE e.embedding IS NULL "
            "OR e.embedding_model IS DISTINCT FROM :model)>0 "
            "ORDER BY max(e.updated_at) FILTER (WHERE e.embedding IS NOT NULL "
            "AND e.embedding_model=:model) NULLS FIRST, e.organization_id LIMIT 1"
        ), {"model": model})
        if org is None:
            return 0

        async with AsyncSessionLocal() as session:
            retriever = ConsultantEvidenceRetriever(session, uuid.UUID(str(org)))
            count = await asyncio.wait_for(
                retriever.embed_missing(
                    api_key=api_key,
                    provider=config.rag_embedding_provider,
                    model=config.rag_embedding_model,
                    batch_size=config.rag_backfill_batch_size,
                    max_batches=1,
                ),
                timeout=30,
            )
        # The transaction-scoped lock is released by closing the lease session.
        return count


async def run_embedding_backfill(stop: asyncio.Event, settings: Settings) -> None:
    config = get_opportunity_intelligence_settings()
    key = config.rag_embedding_api_key
    if not key and config.rag_embedding_provider == "gemini":
        key = settings.gemini_api_key
    if not config.independent_backfill_enabled or not key:
        logger.info("Independent embedding backfill disabled or missing credentials")
        return
    logger.info("Independent embedding backfill started: batch=%s interval=%s",
                config.rag_backfill_batch_size, config.rag_backfill_interval_seconds)
    failures = 0
    while not stop.is_set():
        delay = config.rag_backfill_interval_seconds
        try:
            count = await backfill_once(config, key)
            if count:
                logger.info("Independent embedding backfill committed: records=%s", count)
            failures = 0
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failures += 1
            reason, delay = failure_cooldown(config, failures, exc)
            logger.warning(
                "Embedding backfill paused: error_type=%s provider_status=%s "
                "reason=%s cooldown_seconds=%s",
                type(exc).__name__,
                getattr(exc, "status_code", getattr(exc, "code", "unknown")),
                reason, delay,
            )
        try:
            await asyncio.wait_for(
                stop.wait(),
                timeout=delay,
            )
        except TimeoutError:
            pass
