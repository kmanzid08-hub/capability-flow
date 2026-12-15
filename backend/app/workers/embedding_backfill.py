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
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.opportunity_config import (
    OpportunityIntelligenceSettings,
    get_opportunity_intelligence_settings,
)
from app.db.session import AsyncSessionLocal
from app.services.ai_provider_health import classify_provider_failure
from app.services.consultant_retrieval import ConsultantEvidenceRetriever
from app.services.evidence_change_signal import register_sync_wakeup, unregister_sync_wakeup
from app.services.matching import MatchingEngine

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


async def foreground_busy(session: AsyncSession) -> bool:
    return bool(await session.scalar(text(
        "SELECT EXISTS (SELECT 1 FROM ai_jobs "
        "WHERE status='RUNNING' OR (status IN ('QUEUED','RETRYING') "
        "AND available_at<=now()))"
    )))


async def synchronize_evidence_once(config: OpportunityIntelligenceSettings) -> tuple[int, int]:
    """Discover all active tenants, even ones with no previous tender analysis.

    This maintenance pass is independent of provider credentials/cooldowns.
    Only structured evidence is synchronized; no raw document/contact data.
    """
    model = f"{config.rag_embedding_provider}:{config.rag_embedding_model}"
    changed = reused = 0
    async with AsyncSessionLocal() as lease:
        if lease.bind is None or lease.bind.dialect.name != "postgresql":
            return 0, 0
        if not await lease.scalar(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": _LOCK_ID},
        ):
            return 0, 0
        if await foreground_busy(lease):
            return 0, 0
        orgs = list(await lease.scalars(text(
            "SELECT DISTINCT o.id FROM organizations o JOIN people p "
            "ON p.organization_id=o.id WHERE o.status='ACTIVE' "
            "AND p.profile_status != 'ARCHIVED' ORDER BY o.id"
        )))
        for org in orgs:
            if await foreground_busy(lease):
                break
            org_id = uuid.UUID(str(org))
            person_ids = list(await lease.scalars(text(
                "SELECT id FROM people WHERE organization_id=:org "
                "AND profile_status != 'ARCHIVED' ORDER BY id"
            ), {"org": org_id}))
            for offset in range(0, len(person_ids), 12):
                if await foreground_busy(lease):
                    break
                async with AsyncSessionLocal() as session:
                    batch_ids = [uuid.UUID(str(pid)) for pid in person_ids[offset:offset + 12]]
                    profiles = await MatchingEngine(session, org_id).load_profiles(batch_ids)
                    retriever = ConsultantEvidenceRetriever(session, org_id)
                    changed += await retriever.refresh(profiles)
                    await session.commit()
            if not await foreground_busy(lease):
                async with AsyncSessionLocal() as session:
                    reused += await ConsultantEvidenceRetriever(
                        session, org_id,
                    ).recycle_embeddings(model, limit=500)
        return changed, reused


async def log_embedding_coverage(config: OpportunityIntelligenceSettings) -> None:
    """Report database-verified aggregate counts without exposing tenant information."""
    model = f"{config.rag_embedding_provider}:{config.rag_embedding_model}"
    async with AsyncSessionLocal() as session:
        if session.bind is None or session.bind.dialect.name != "postgresql":
            return
        row = (await session.execute(text(
            "SELECT count(*) AS total, "
            "count(*) FILTER (WHERE e.embedding IS NOT NULL) AS any_model, "
            "count(*) FILTER (WHERE e.embedding IS NOT NULL "
            "AND e.embedding_model=:model) AS current_model, "
            "count(DISTINCT e.person_id) AS people, "
            "count(DISTINCT e.person_id) FILTER (WHERE e.embedding IS NOT NULL "
            "AND e.embedding_model=:model) AS embedded_people "
            "FROM consultant_evidence_index e "
            "JOIN people p ON p.id=e.person_id AND p.organization_id=e.organization_id "
            "JOIN organizations o ON o.id=e.organization_id "
            "WHERE p.profile_status != 'ARCHIVED' AND o.status='ACTIVE'"
        ), {"model": model})).one()
        logger.info(
            "Embedding coverage: model=%s total=%s any_model=%s "
            "current_model=%s pending=%s people=%s embedded_people=%s",
            model, row.total, row.any_model, row.current_model,
            row.total - row.current_model, row.people, row.embedded_people,
        )


async def run_evidence_sync(
    stop: asyncio.Event, backfill_wakeup: asyncio.Event | None = None,
) -> None:
    config = get_opportunity_intelligence_settings()
    logger.info("Independent evidence synchronization started")
    wakeup = asyncio.Event()
    register_sync_wakeup(wakeup)
    try:
        while not stop.is_set():
            wakeup.clear()
            try:
                changed, reused = await synchronize_evidence_once(config)
                logger.info(
                    "Independent evidence synchronization: changed=%s reused_vectors=%s",
                    changed, reused,
                )
                await log_embedding_coverage(config)
                if changed and backfill_wakeup is not None:
                    backfill_wakeup.set()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Independent evidence synchronization failed")
            try:
                await asyncio.wait_for(wakeup.wait(), timeout=config.rag_sync_interval_seconds)
            except TimeoutError:
                pass
    finally:
        unregister_sync_wakeup(wakeup)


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
        if await foreground_busy(lease):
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
            reused = await retriever.recycle_embeddings(
                model, limit=config.rag_backfill_batch_size,
            )
            if reused:
                return reused
            count = await asyncio.wait_for(
                retriever.embed_missing(
                    api_key=api_key,
                    provider=config.rag_embedding_provider,
                    model=config.rag_embedding_model,
                    batch_size=config.rag_backfill_batch_size,
                    max_batches=1,
                ),
                timeout=150 if config.rag_embedding_provider == "self_hosted" else 30,
            )
        # The transaction-scoped lock is released by closing the lease session.
        return count


async def run_embedding_backfill(
    stop: asyncio.Event, settings: Settings, wakeup: asyncio.Event | None = None,
) -> None:
    config = get_opportunity_intelligence_settings()
    key = config.rag_embedding_api_key
    if not key and config.rag_embedding_provider != "self_hosted":
        key = (
            settings.gemini_api_key if config.rag_embedding_provider == "gemini"
            else settings.openai_api_key
        )
    if not config.independent_backfill_enabled or not key:
        logger.info("Independent embedding backfill disabled or missing credentials")
        return
    logger.info("Independent embedding backfill started: batch=%s interval=%s",
                config.rag_backfill_batch_size, config.rag_backfill_interval_seconds)
    failures = 0
    while not stop.is_set():
        delay = config.rag_backfill_interval_seconds
        if wakeup is not None:
            wakeup.clear()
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
            # Never bypass provider cooldown due to fresh evidence.
            event = wakeup if wakeup is not None and not failures else stop
            await asyncio.wait_for(event.wait(), timeout=delay)
        except TimeoutError:
            pass
