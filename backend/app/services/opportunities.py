import asyncio
import hashlib
import logging
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from typing import BinaryIO

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.opportunity_config import get_opportunity_intelligence_settings
from app.db.session import AsyncSessionLocal
from app.models.opportunity import (
    CandidateMatch,
    CapabilityGap,
    Opportunity,
    OpportunityAnalysis,
    OpportunityRequirement,
    OpportunityRole,
    OpportunitySource,
    RecommendedTeam,
    RecommendedTeamMember,
    RequirementMatch,
    TeamRequirement,
)
from app.models.opportunity_enums import (
    AnalysisStatus,
    MatchStatus,
    OpportunitySourceType,
    OpportunityStatus,
    RequirementImportance,
    TeamStatus,
)
from app.repositories.opportunities import OpportunityRepository
from app.schemas.opportunity import ExtractedOpportunity, OpportunityCreate, OpportunityUpdate
from app.services.ai_jobs import AIJobService
from app.services.analysis_checkpoints import (
    CHECKPOINT_VERSION,
    candidate_facts,
    checkpoint_data,
    completed_extraction,
    profile_fingerprint,
    restore_role,
    role_fingerprint,
)
from app.services.consultant_retrieval import (
    ConsultantEvidenceRetriever,
    fuse_rankings,
    shortlist_metrics,
    summarize_shadow_recall,
)
from app.services.embedding_readiness import (
    permanent_query_failure,
    shadow_query_ready,
    wait_for_embedding_service,
)
from app.services.explicit_staffing import reconcile_explicit_staffing
from app.services.matching import CandidateEvaluation, MatchingEngine, PersonProfile
from app.services.opportunity_metadata import suggest_metadata
from app.services.opportunity_source_storage import OpportunitySourceStorage
from app.services.requirement_deduplication import (
    linked_proof_groups,
    reconcile_duplicate_requirements,
)
from app.services.requirement_extraction import (
    GeminiRequirementExtractor,
    RequirementExtractionError,
)
from app.services.requirement_normalization import (
    normalize_requirement_fields,
    normalize_requirement_minimum_count,
    normalize_requirement_type,
)
from app.services.source_grounding import (
    reconcile_preferred_requirements,
    reconcile_source_roles,
    review_source_requirements,
)
from app.services.source_ingestion import (
    OpportunitySourceIngestionService,
    SourceIngestionError,
)
from app.services.team_optimizer import (
    RoleCandidateSet,
    TeamAssignment,
    TeamOptimizer,
    TeamOption,
    credible_role_sets,
    distinct_assignments,
    evidence_rank_score,
    staffing_class,
)

logger = logging.getLogger(__name__)


def staffing_terms(data: dict[str, object]) -> dict[str, list[str]]:
    """Compare qualification terms independently of provider order and prose."""
    terms: dict[str, list[str]] = {}

    def collect(scope: str, items: object) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict) or item.get("importance") != "mandatory":
                continue
            fields = [
                item.get(k) for k in (
                    "requirement_type", "minimum_count", "minimum_years",
                    "minimum_degree_level", "operator", "evidence_required",
                )
            ]
            values = sorted(str(v).casefold() for v in item.get("values") or [])
            target = item.get("normalized_value") or ("" if values else item.get("label"))
            terms.setdefault(scope, []).append(str((fields, target, values)).casefold())

    collect("Team", data.get("team_requirements"))
    roles = data.get("roles")
    if isinstance(roles, list):
        for role in roles:
            if isinstance(role, dict):
                title = str(role.get("title")).strip().casefold()
                terms.setdefault(title, []).append(str((
                    role.get("quantity"), role.get("is_mandatory"),
                )))
                collect(title, role.get("requirements"))
    return {scope: sorted(entries) for scope, entries in terms.items()}


@dataclass(frozen=True)
class TeamConstraintAssessment:
    fully_satisfied: bool
    needs_verification: bool
    confirmed_gap_labels: tuple[str, ...]
    unverified_labels: tuple[str, ...]


def _candidate_rank_key(
    item: CandidateEvaluation,
) -> tuple[int, bool, bool, float, float, float]:
    support = getattr(item, "supporting_requirement_count", None)
    priority = (
        {"qualified": 3, "verification": 2, "partial": 1, "unsupported": 0}[
            staffing_class(item)
        ] if support is not None else 1
    )
    return (
        priority,
        not item.mandatory_failed,
        not item.mandatory_unverified,
        # Small tie-break credit for actual comparable project assignments.
        evidence_rank_score(item),
        float(item.score),
        float(item.role_relevance_score),
    )


def _retain_top_candidate_evaluations(
    evaluations: list[CandidateEvaluation],
    limit: int,
) -> None:
    if limit <= 0:
        evaluations.clear()
        return
    evaluations.sort(key=_candidate_rank_key, reverse=True)
    del evaluations[limit:]


class OpportunityService:
    def __init__(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> None:
        self.session = session
        self.organization_id = organization_id
        self.user_id = user_id
        self.repo = OpportunityRepository(session, organization_id)
        self.ingestion = OpportunitySourceIngestionService()
        self.source_storage = OpportunitySourceStorage()
        self.matching = MatchingEngine(session, organization_id)
        self.optimizer = TeamOptimizer()
        self.settings = get_opportunity_intelligence_settings()

    async def list_opportunities(self) -> list[Opportunity]:
        return await self.repo.list_opportunities()

    async def get(self, opportunity_id: uuid.UUID) -> Opportunity:
        item = await self.repo.get(opportunity_id)
        if item is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Opportunity not found")
        return item

    async def create(self, data: OpportunityCreate) -> Opportunity:
        item = Opportunity(
            organization_id=self.organization_id,
            title=data.title,
            client_name=data.client_name,
            reference_number=data.reference_number,
            description=data.description,
            source_url=str(data.source_url) if data.source_url else None,
            deadline_at=data.deadline_at,
            external_source=data.external_source,
            external_id=data.external_id,
            internal_notes=data.internal_notes,
            created_by_user_id=self.user_id,
            updated_by_user_id=self.user_id,
        )
        self.repo.add(item)
        await self.session.commit()
        await self.session.refresh(item)
        return item

    async def update(
        self,
        opportunity_id: uuid.UUID,
        data: OpportunityUpdate,
    ) -> Opportunity:
        item = await self.get(opportunity_id)
        values = data.model_dump(exclude_unset=True)

        requested_status = values.pop("status", None)
        if "source_url" in values and values["source_url"] is not None:
            values["source_url"] = str(values["source_url"])

        for field, value in values.items():
            setattr(item, field, value)

        if requested_status is not None and requested_status != item.status:
            self._apply_status_transition(item, requested_status)

        item.updated_by_user_id = self.user_id
        await self.session.commit()
        await self.session.refresh(item)
        return item

    def _apply_status_transition(
        self,
        item: Opportunity,
        target: OpportunityStatus,
    ) -> None:
        allowed: dict[OpportunityStatus, set[OpportunityStatus]] = {
            OpportunityStatus.NEW: {
                OpportunityStatus.NEEDS_REVIEW,
                OpportunityStatus.READY,
                OpportunityStatus.ARCHIVED,
            },
            OpportunityStatus.ANALYZING: {
                OpportunityStatus.NEEDS_REVIEW,
                OpportunityStatus.READY,
            },
            OpportunityStatus.NEEDS_REVIEW: {
                OpportunityStatus.READY,
                OpportunityStatus.NOT_PURSUING,
                OpportunityStatus.ARCHIVED,
            },
            OpportunityStatus.READY: {
                OpportunityStatus.PURSUING,
                OpportunityStatus.NOT_PURSUING,
                OpportunityStatus.ARCHIVED,
            },
            OpportunityStatus.PURSUING: {
                OpportunityStatus.READY,
                OpportunityStatus.SUBMITTED,
                OpportunityStatus.NOT_PURSUING,
                OpportunityStatus.ARCHIVED,
            },
            OpportunityStatus.SUBMITTED: {
                OpportunityStatus.PURSUING,
                OpportunityStatus.WON,
                OpportunityStatus.LOST,
                OpportunityStatus.ARCHIVED,
            },
            OpportunityStatus.WON: {
                OpportunityStatus.ARCHIVED,
            },
            OpportunityStatus.LOST: {
                OpportunityStatus.PURSUING,
                OpportunityStatus.ARCHIVED,
            },
            OpportunityStatus.NOT_PURSUING: {
                OpportunityStatus.READY,
                OpportunityStatus.PURSUING,
                OpportunityStatus.ARCHIVED,
            },
            OpportunityStatus.ARCHIVED: set(),
        }

        if target not in allowed[item.status]:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"Cannot move opportunity from {item.status.value} to {target.value}",
            )

        now = datetime.now(UTC)

        if target in {
            OpportunityStatus.PURSUING,
            OpportunityStatus.NOT_PURSUING,
        }:
            item.decision_at = now
            item.decision_by_user_id = self.user_id

        if target == OpportunityStatus.SUBMITTED:
            if item.selected_team_id is None:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "Select a team before marking the opportunity submitted",
                )
            if item.decision_at is None:
                item.decision_at = now
                item.decision_by_user_id = self.user_id
            item.submitted_at = now
            item.submitted_by_user_id = self.user_id

        if target in {
            OpportunityStatus.WON,
            OpportunityStatus.LOST,
        }:
            if item.submitted_at is None:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "An opportunity must be submitted before recording an outcome",
                )
            item.outcome_at = now
            item.outcome_by_user_id = self.user_id

        item.status = target

    async def select_team(
        self,
        opportunity_id: uuid.UUID,
        team_id: uuid.UUID,
    ) -> Opportunity:
        item = await self.get(opportunity_id)

        if item.status not in {
            OpportunityStatus.READY,
            OpportunityStatus.PURSUING,
        }:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "A team can only be selected while an opportunity is ready or pursuing",
            )

        analysis = await self.analysis(opportunity_id)
        team = await self.session.scalar(
            select(RecommendedTeam).where(
                RecommendedTeam.id == team_id,
                RecommendedTeam.analysis_id == analysis.id,
                RecommendedTeam.opportunity_id == opportunity_id,
                RecommendedTeam.organization_id == self.organization_id,
            )
        )
        if team is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Recommended team not found")

        if item.selected_team_id and item.selected_team_id != team.id:
            previous = await self.session.scalar(
                select(RecommendedTeam).where(
                    RecommendedTeam.id == item.selected_team_id,
                    RecommendedTeam.organization_id == self.organization_id,
                )
            )
            if previous is not None:
                previous.status = TeamStatus.RECOMMENDED

        team.status = TeamStatus.SELECTED
        item.selected_team_id = team.id
        item.selected_team_at = datetime.now(UTC)
        item.selected_team_by_user_id = self.user_id
        item.updated_by_user_id = self.user_id

        await self.session.commit()
        await self.session.refresh(item)
        return item

    async def sources(self, opportunity_id: uuid.UUID) -> list[OpportunitySource]:
        await self.get(opportunity_id)
        return list(
            await self.session.scalars(
                select(OpportunitySource)
                .where(
                    OpportunitySource.opportunity_id == opportunity_id,
                    OpportunitySource.organization_id == self.organization_id,
                )
                .order_by(OpportunitySource.created_at.desc())
            )
        )

    async def source(
        self,
        opportunity_id: uuid.UUID,
        source_id: uuid.UUID,
    ) -> OpportunitySource:
        await self.get(opportunity_id)
        source = await self.session.scalar(
            select(OpportunitySource).where(
                OpportunitySource.id == source_id,
                OpportunitySource.opportunity_id == opportunity_id,
                OpportunitySource.organization_id == self.organization_id,
            )
        )
        if source is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Opportunity source not found")
        return source

    async def delete_source(
        self,
        opportunity_id: uuid.UUID,
        source_id: uuid.UUID,
    ) -> None:
        source = await self.source(opportunity_id, source_id)
        self.source_storage.delete(source.storage_path)
        await self.session.delete(source)
        await self.session.commit()

    async def _existing_source_by_hash(
        self,
        opportunity_id: uuid.UUID,
        content_hash: str,
    ) -> OpportunitySource | None:
        source: OpportunitySource | None = await self.session.scalar(
            select(OpportunitySource).where(
                OpportunitySource.opportunity_id == opportunity_id,
                OpportunitySource.organization_id == self.organization_id,
                OpportunitySource.content_hash == content_hash,
            )
        )
        return source

    @staticmethod
    def _valid_reference_number(value: str | None) -> bool:
        if not value:
            return False
        normalized = value.strip().lower().strip(" .,:;-")
        if len(normalized) < 4:
            return False
        blocked = {
            "reference",
            "erence",
            "ref",
            "number",
            "tender",
            "rfp",
            "solicitation",
            "n/a",
            "none",
        }
        return normalized not in blocked

    def _apply_source_metadata(
        self,
        opportunity: Opportunity,
        source: OpportunitySource,
    ) -> None:
        metadata = source.metadata_json or {}
        suggestion = suggest_metadata(
            source.raw_text or "",
            page_title=str(metadata.get("page_title")) if metadata.get("page_title") else None,
            filename=source.original_filename,
        )
        if opportunity.title.strip().lower() in {"untitled opportunity", "new opportunity"}:
            if suggestion.title:
                opportunity.title = suggestion.title
        if (
            opportunity.reference_number is None
            and suggestion.reference_number
            and self._valid_reference_number(suggestion.reference_number)
        ):
            opportunity.reference_number = suggestion.reference_number
        if opportunity.deadline_at is None and suggestion.deadline_at:
            opportunity.deadline_at = suggestion.deadline_at
        if opportunity.description is None and source.raw_text:
            opportunity.description = source.raw_text[:4000]
        opportunity.updated_by_user_id = self.user_id

    async def add_text_source(
        self,
        opportunity_id: uuid.UUID,
        text: str,
        source_type: OpportunitySourceType = OpportunitySourceType.PASTED_TEXT,
        source_url: str | None = None,
    ) -> OpportunitySource:
        opportunity = await self.get(opportunity_id)
        ingested = self.ingestion._finish(text, "text/plain")
        existing = await self._existing_source_by_hash(opportunity_id, ingested.content_hash)
        if existing is not None:
            return existing
        source = OpportunitySource(
            organization_id=self.organization_id,
            opportunity_id=opportunity_id,
            source_type=source_type,
            source_url=source_url,
            raw_text=ingested.text,
            content_hash=ingested.content_hash,
            mime_type=ingested.mime_type,
            metadata_json=ingested.metadata,
            created_by_user_id=self.user_id,
        )
        self.repo.add(source)
        self._apply_source_metadata(opportunity, source)
        await self.session.commit()
        await self.session.refresh(source)
        return source

    async def add_url_source(self, opportunity_id: uuid.UUID, url: str) -> OpportunitySource:
        opportunity = await self.get(opportunity_id)
        ingested = await self.ingestion.from_url(url)
        existing = await self._existing_source_by_hash(opportunity_id, ingested.content_hash)
        if existing is not None:
            return existing

        # Pilot mode: keep fetched source text and metadata in PostgreSQL.
        # Do not persist URL snapshots to the web service filesystem.
        stored_filename = None
        storage_path = None

        source = OpportunitySource(
            organization_id=self.organization_id,
            opportunity_id=opportunity_id,
            source_type=OpportunitySourceType.URL,
            source_url=url,
            original_filename=ingested.suggested_filename,
            stored_filename=stored_filename,
            storage_path=storage_path,
            file_size=None,
            raw_text=ingested.text,
            content_hash=ingested.content_hash,
            mime_type=ingested.mime_type,
            metadata_json=ingested.metadata,
            created_by_user_id=self.user_id,
        )
        self.repo.add(source)
        if opportunity.source_url is None:
            opportunity.source_url = url
        self._apply_source_metadata(opportunity, source)
        await self.session.commit()
        await self.session.refresh(source)
        return source

    async def add_upload_source(
        self,
        opportunity_id: uuid.UUID,
        upload: UploadFile,
        filename: str,
        mime_type: str | None,
    ) -> OpportunitySource:
        opportunity = await self.get(opportunity_id)

        await upload.seek(0)
        file_size = await run_in_threadpool(self._stream_size, upload.file)
        if file_size <= 0:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Opportunity document is empty",
            )
        if file_size > self.settings.opportunity_max_source_bytes:
            limit_mb = self.settings.opportunity_max_source_bytes // (1024 * 1024)
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE,
                f"Opportunity document exceeds {limit_mb} MB",
            )

        # Document parsers may close the file object they receive (notably
        # DOCX/ZIP readers). Preserve an independent upload snapshot so the
        # subsequent object-storage copy never seeks a closed upload stream.
        with tempfile.TemporaryDirectory(prefix="cf-source-") as temp_dir:
            snapshot = Path(temp_dir) / "source-upload"
            await run_in_threadpool(self.source_storage._copy_stream, upload.file, snapshot)
            try:
                with snapshot.open("rb") as ingestion_stream:
                    ingested = await run_in_threadpool(
                        self.ingestion.from_fileobj,
                        ingestion_stream,
                        filename,
                        mime_type,
                        file_size,
                    )
            except SourceIngestionError as exc:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    str(exc),
                ) from exc

            existing = await self._existing_source_by_hash(
                opportunity_id, ingested.content_hash
            )
            if existing is not None:
                return existing

            suffix = filename.rsplit(".", 1)[-1].lower() if "." in filename else "other"
            source_type = {
                "pdf": OpportunitySourceType.PDF,
                "docx": OpportunitySourceType.DOCX,
                "xlsx": OpportunitySourceType.XLSX,
                "xlsm": OpportunitySourceType.XLSX,
                "pptx": OpportunitySourceType.PPTX,
            }.get(suffix, OpportunitySourceType.OTHER)

            with snapshot.open("rb") as storage_stream:
                stored_filename, storage_path = await self.source_storage.store_fileobj(
                    organization_id=self.organization_id,
                    opportunity_id=opportunity_id,
                    source=storage_stream,
                    filename=filename,
                    file_size=file_size,
                    mime_type=mime_type or ingested.mime_type,
                )

        source = OpportunitySource(
            organization_id=self.organization_id,
            opportunity_id=opportunity_id,
            source_type=source_type,
            original_filename=filename,
            stored_filename=stored_filename,
            storage_path=storage_path,
            file_size=file_size,
            mime_type=mime_type or ingested.mime_type,
            raw_text=ingested.text,
            content_hash=ingested.content_hash,
            metadata_json=ingested.metadata,
            created_by_user_id=self.user_id,
        )
        self.repo.add(source)
        self._apply_source_metadata(opportunity, source)
        await self.session.commit()
        await self.session.refresh(source)
        return source

    @staticmethod
    def _stream_size(source: BinaryIO) -> int:
        original = source.tell()
        source.seek(0, 2)
        size = source.tell()
        source.seek(original)
        return int(size)

    async def add_file_source(
        self,
        opportunity_id: uuid.UUID,
        content: bytes,
        filename: str,
        mime_type: str | None,
    ) -> OpportunitySource:
        opportunity = await self.get(opportunity_id)
        ingested = self.ingestion.from_bytes(content, filename, mime_type)
        existing = await self._existing_source_by_hash(opportunity_id, ingested.content_hash)
        if existing is not None:
            return existing
        suffix = filename.rsplit(".", 1)[-1].lower() if "." in filename else "other"
        source_type = {
            "pdf": OpportunitySourceType.PDF,
            "docx": OpportunitySourceType.DOCX,
            "xlsx": OpportunitySourceType.XLSX,
            "xlsm": OpportunitySourceType.XLSX,
            "pptx": OpportunitySourceType.PPTX,
        }.get(suffix, OpportunitySourceType.OTHER)
        stored_filename, storage_path = self.source_storage.store(
            organization_id=self.organization_id,
            opportunity_id=opportunity_id,
            content=content,
            filename=filename,
        )
        source = OpportunitySource(
            organization_id=self.organization_id,
            opportunity_id=opportunity_id,
            source_type=source_type,
            original_filename=filename,
            stored_filename=stored_filename,
            storage_path=storage_path,
            file_size=len(content),
            mime_type=mime_type or ingested.mime_type,
            raw_text=ingested.text,
            content_hash=ingested.content_hash,
            metadata_json=ingested.metadata,
            created_by_user_id=self.user_id,
        )
        self.repo.add(source)
        self._apply_source_metadata(opportunity, source)
        await self.session.commit()
        await self.session.refresh(source)
        return source

    async def _recover_stale_analysis(
        self,
        opportunity_id: uuid.UUID,
        *,
        max_age: timedelta = timedelta(minutes=30),
        respect_active_job: bool = True,
    ) -> None:
        """Recover an analysis left active after a worker/process restart."""
        item = await self.repo.latest_analysis(opportunity_id)
        if item is None:
            return

        active_statuses = {
            AnalysisStatus.ANALYZING,
            AnalysisStatus.MATCHING,
            AnalysisStatus.BUILDING_TEAM,
        }
        if item.status not in active_statuses or item.started_at is None:
            return

        started_at = item.started_at
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=UTC)

        if datetime.now(UTC) - started_at <= max_age:
            return

        if respect_active_job:
            job_service = AIJobService(
                self.session,
                self.organization_id,
                self.user_id,
            )
            if await job_service.opportunity_job_active(opportunity_id):
                # The durable queue is the source of truth for active work.
                # Do not let GET polling falsely fail a healthy long-running job.
                await self.session.commit()
                return

        item.status = AnalysisStatus.FAILED
        item.error_message = (
            "Analysis stopped because it remained active for more than "
            f"{int(max_age.total_seconds() // 60)} minutes. "
            "This usually happens when the analysis worker is restarted or "
            "an AI provider does not return. Start the analysis again."
        )
        item.completed_at = datetime.now(UTC)

        opportunity = await self.get(opportunity_id)
        if opportunity.status == OpportunityStatus.ANALYZING:
            opportunity.status = OpportunityStatus.NEEDS_REVIEW

        await self.session.commit()

    async def analyze(
        self,
        opportunity_id: uuid.UUID,
        *,
        resume_interrupted: bool = False,
        reuse_analysis_version: int | None = None,
        resume_job_id: uuid.UUID | None = None,
        job_queued_at: datetime | None = None,
        job_attempt: int = 1,
    ) -> OpportunityAnalysis:
        if resume_interrupted:
            await self._recover_stale_analysis(
                opportunity_id,
                max_age=timedelta(seconds=0),
                respect_active_job=False,
            )
        opportunity = await self.get(opportunity_id)
        workflow_status = opportunity.status
        workflow_locked = workflow_status in {
            OpportunityStatus.PURSUING,
            OpportunityStatus.NOT_PURSUING,
            OpportunityStatus.SUBMITTED,
            OpportunityStatus.WON,
            OpportunityStatus.LOST,
            OpportunityStatus.ARCHIVED,
        }
        sources = list(
            await self.session.scalars(
                select(OpportunitySource)
                .where(
                    OpportunitySource.opportunity_id == opportunity_id,
                    OpportunitySource.organization_id == self.organization_id,
                )
                .order_by(OpportunitySource.created_at)
            )
        )
        source_text = "\n\n".join(source.raw_text or "" for source in sources).strip()
        if not source_text:
            if opportunity.description:
                source_text = opportunity.description
            else:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    "Add a readable source before analysis",
                )
        # A previous failed analysis can contain fully verified chunks of this
        # exact tender. Never mix results from a changed document or chunk size.
        previous = await self.repo.latest_analysis(opportunity_id)
        if (
            previous is not None and resume_job_id is not None
            and previous.status in {AnalysisStatus.COMPLETE, AnalysisStatus.NEEDS_REVIEW}
            and previous.source_snapshot == source_text
            and (previous.extracted_metadata or {}).get("_resume_job_id") == str(resume_job_id)
        ):
            return previous
        version = await self.repo.next_analysis_version(opportunity_id)
        analysis = OpportunityAnalysis(
            organization_id=self.organization_id,
            opportunity_id=opportunity_id,
            version=version,
            status=AnalysisStatus.ANALYZING,
            model_name=None,
            started_at=datetime.now(UTC),
            source_snapshot=source_text,
            created_by_user_id=self.user_id,
        )
        self.repo.add(analysis)
        if not workflow_locked:
            opportunity.status = OpportunityStatus.ANALYZING
        await self.session.commit()
        await self.session.refresh(analysis)
        analysis_id = analysis.id
        # refresh() opens a transaction; close it before multi-minute AI extraction.
        await self.session.commit()
        # Wake the free embedding service only for a real evaluation, in
        # parallel with extraction. This task has a finite deadline and is
        # cancelled on every exit, including an interrupted durable job.
        embedding_readiness = None
        if (
            self.settings.rag_shadow_enabled
            and self.settings.rag_embedding_provider == "self_hosted"
            and self.settings.rag_embedding_service_url
            and self.settings.rag_embedding_api_key
        ):
            embedding_readiness = asyncio.create_task(
                wait_for_embedding_service(
                    self.settings.rag_embedding_service_url,
                    self.settings.rag_embedding_model,
                ),
                name="opportunity-embedding-readiness",
            )
        try:
            extraction_started = perf_counter()
            reused_extraction = completed_extraction(previous, source_text, resume_job_id)
            retry_checkpoint = checkpoint_data(previous) if reused_extraction is not None else {}
            reused_model = (
                previous.model_name if reused_extraction is not None and previous else None
            )
            if reused_extraction is not None:
                logger.info("Resuming durable extraction: opportunity=%s job=%s",
                            opportunity_id, resume_job_id)
            if reuse_analysis_version is not None:
                saved = await self.session.scalar(
                    select(OpportunityAnalysis).where(
                        OpportunityAnalysis.organization_id == self.organization_id,
                        OpportunityAnalysis.opportunity_id == opportunity_id,
                        OpportunityAnalysis.version == reuse_analysis_version,
                        OpportunityAnalysis.status.in_(
                            [AnalysisStatus.NEEDS_REVIEW, AnalysisStatus.COMPLETE]
                        ),
                    )
                )
                if (
                    saved is None
                    or saved.source_snapshot != source_text
                    or not isinstance(saved.extracted_metadata, dict)
                ):
                    raise HTTPException(
                        status.HTTP_422_UNPROCESSABLE_ENTITY,
                        "Saved requirements are no longer available for this source. "
                        "Re-analyze instead.",
                    )
                try:
                    reused_extraction = ExtractedOpportunity.model_validate(
                        saved.extracted_metadata
                    )
                except ValueError as exc:
                    raise HTTPException(
                        status.HTTP_422_UNPROCESSABLE_ENTITY,
                        "Saved requirements are incomplete or invalid. Re-analyze instead.",
                    ) from exc
                reused_model = saved.model_name
            if reused_extraction is not None:
                extracted = reused_extraction
                analysis.model_name = reused_model
                logger.info(
                    "Reusing completed extraction for matching: opportunity=%s version=%s",
                    opportunity_id, reuse_analysis_version,
                )
            else:
                extractor = GeminiRequirementExtractor()
                capped_source = source_text[
                    : extractor.opportunity_settings.opportunity_max_source_characters
                ]
                expected_hash = hashlib.sha256(capped_source.encode("utf-8")).hexdigest()
                chunks_count = len(extractor._chunk_source(capped_source))
                cached_parts: dict[int, list[ExtractedOpportunity]] = {}
                if previous is not None and previous.status == AnalysisStatus.FAILED:
                    # Recover verified sections from consecutive interrupted analyses.
                    # Earlier releases could lose a checkpoint when a later retry
                    # failed before saving a new section. Never cross a successful
                    # analysis or reuse sections from a changed source.
                    history = await self.session.scalars(
                        select(OpportunityAnalysis)
                        .where(
                            OpportunityAnalysis.opportunity_id == opportunity_id,
                            OpportunityAnalysis.organization_id == self.organization_id,
                            OpportunityAnalysis.version < version,
                        )
                        .order_by(OpportunityAnalysis.version.desc())
                        .limit(24)
                    )
                    for prior in history:
                        if prior.status != AnalysisStatus.FAILED:
                            break
                        if prior.source_snapshot != source_text:
                            break
                        if not isinstance(prior.extracted_metadata, dict):
                            continue
                        checkpoint = prior.extracted_metadata.get("_chunk_checkpoint")
                        if not (
                            isinstance(checkpoint, dict)
                            and checkpoint.get("source_sha256") == expected_hash
                            and checkpoint.get("chunk_count") == chunks_count
                            and isinstance(checkpoint.get("parts"), dict)
                        ):
                            continue
                        for raw_index, payload in checkpoint["parts"].items():
                            try:
                                index = int(raw_index)
                                if (
                                    index in cached_parts
                                    or not 1 <= index <= chunks_count
                                    or not isinstance(payload, list)
                                    or not payload
                                ):
                                    continue
                                cached_parts[index] = [
                                    ExtractedOpportunity.model_validate(part)
                                    for part in payload
                                ]
                            except (ValueError, TypeError):
                                continue
                checkpoint_parts: dict[str, list[dict[str, object]]] = {
                    str(index): [part.model_dump(mode="json") for part in group]
                    for index, group in cached_parts.items()
                }

                async def persist_checkpoint() -> None:
                    # Never share the mutable checkpoint map with the ORM JSON
                    # attribute. Mutating an aliased map before assignment can
                    # leave SQLAlchemy seeing equal old/new values and skip UPDATE.
                    analysis.extracted_metadata = {
                        "_chunk_checkpoint": {
                            "source_sha256": expected_hash,
                            "chunk_count": chunks_count,
                            "parts": dict(checkpoint_parts),
                        }
                    }
                    await self.session.commit()

                # Carry recovered sections into the new analysis immediately,
                # even if its first new provider request fails.
                if checkpoint_parts:
                    await persist_checkpoint()

                async def checkpoint_complete(
                    index: int, parts: list[ExtractedOpportunity]
                ) -> None:
                    checkpoint_parts[str(index)] = [
                        part.model_dump(mode="json") for part in parts
                    ]
                    await persist_checkpoint()

                extracted = await extractor.extract(
                    source_text,
                    completed_chunks=cached_parts,
                    on_chunk_completed=checkpoint_complete,
                )
                analysis.model_name = extractor.model_name
            await self.session.commit()
            extracted = reconcile_explicit_staffing(extracted, source_text)
            extracted, merged_roles = reconcile_source_roles(extracted, source_text)
            extracted, preferred_corrected = reconcile_preferred_requirements(
                extracted, source_text,
            )
            extracted, duplicates_removed = reconcile_duplicate_requirements(
                extracted, source_text,
            )
            source_review = review_source_requirements(extracted, source_text, merged_roles)
            changed_scopes: list[str] = []
            if (
                reused_extraction is None and previous is not None
                and previous.source_snapshot == source_text
                and previous.status in {AnalysisStatus.COMPLETE, AnalysisStatus.NEEDS_REVIEW}
                and isinstance(previous.extracted_metadata, dict)
            ):
                before = staffing_terms(previous.extracted_metadata)
                after = staffing_terms(extracted.model_dump(mode="json"))
                changed_scopes = sorted(
                    key for key in before.keys() | after.keys()
                    if before.get(key) != after.get(key)
                )
                if changed_scopes:
                    logger.warning(
                        "Staffing terms changed on unchanged source: analysis=%s scopes=%s",
                        analysis.id, len(changed_scopes),
                    )
            await self._persist_extracted(
                opportunity, analysis, extracted, resume_job_id=resume_job_id,
                retry_checkpoint=retry_checkpoint,
            )
            extraction_seconds = round(perf_counter() - extraction_started, 3)
            self._save_diagnostic(analysis, "source", {
                "changed_scopes": changed_scopes,
                **source_review.as_json(), "preferred_corrected": preferred_corrected,
                "duplicate_requirements_removed": duplicates_removed,
            })

            unresolved = [
                role.title for role in extracted.roles
                if not any(
                    req.importance != RequirementImportance.INFORMATIONAL
                    for req in role.requirements
                )
            ]
            partial_review = bool(unresolved or source_review.missing_role_headings)
            has_assessable_requirements = len(unresolved) < len(extracted.roles)

            if not extracted.roles or not has_assessable_requirements:
                analysis.status = AnalysisStatus.NEEDS_REVIEW
                analysis.readiness_score = None
                analysis.completed_at = datetime.now(UTC)
                analysis.error_message = (
                    "The source was read successfully, but no assessable role qualifications "
                    "were extracted. Review the source and extracted roles before matching."
                )
                if not workflow_locked:
                    opportunity.status = OpportunityStatus.NEEDS_REVIEW
                await self.session.commit()
                await self.session.refresh(analysis)
                return analysis

            analysis.status = AnalysisStatus.MATCHING
            await self.session.commit()
            await self._run_matching(
                opportunity, analysis, partial_review=partial_review,
                retry_checkpoint=retry_checkpoint, resume_job_id=resume_job_id,
                embedding_readiness=embedding_readiness,
            )
            analysis.status = (
                AnalysisStatus.NEEDS_REVIEW
                if partial_review
                else AnalysisStatus.COMPLETE
            )
            if partial_review:
                analysis.error_message = (
                    "Matching is limited to roles with extracted qualifications. "
                    "Review missing requirements for: "
                    + "; ".join([*unresolved, *source_review.missing_role_headings])
                    + ". Full team recommendations and readiness remain unverified."
                )
                analysis.readiness_score = None
            if changed_scopes:
                analysis.status = AnalysisStatus.NEEDS_REVIEW
                analysis.error_message = (
                    "Staffing requirements changed on unchanged source. Check "
                    + ", ".join(changed_scopes)[:300]
                    + " against the original. Use Refresh matching to keep requirements fixed. "
                    + (analysis.error_message or "")
                )
                analysis.readiness_score = None
                partial_review = True
            analysis.completed_at = datetime.now(UTC)
            queued_at = job_queued_at or analysis.started_at or analysis.completed_at
            if queued_at.tzinfo is None:
                queued_at = queued_at.replace(tzinfo=UTC)
            elapsed_seconds = (analysis.completed_at - queued_at).total_seconds()
            performance = (analysis.analysis_diagnostics or {}).get("performance")
            self._save_diagnostic(analysis, "performance", {
                **(performance if isinstance(performance, dict) else {}),
                "total_elapsed_seconds": round(elapsed_seconds, 3),
                "extraction_seconds": extraction_seconds,
                "attempts": job_attempt,
                "extraction_reused": reused_extraction is not None,
            })
            if not workflow_locked:
                opportunity.status = (
                    OpportunityStatus.NEEDS_REVIEW
                    if partial_review
                    else OpportunityStatus.READY
                )
            await self.session.commit()
            await self.session.refresh(analysis)
            logger.info(
                "Opportunity analysis completed: opportunity=%s analysis=%s version=%s "
                "status=%s attempt=%s elapsed_seconds=%.3f extraction_seconds=%.3f "
                "extraction_reused=%s readiness=%s",
                opportunity_id, analysis.id, analysis.version, analysis.status.value,
                job_attempt, elapsed_seconds,
                extraction_seconds, reused_extraction is not None, analysis.readiness_score,
            )
            diagnostics = analysis.analysis_diagnostics or {}
            final_readiness = diagnostics.get("readiness")
            if isinstance(final_readiness, dict):
                logger.info(
                    "Opportunity qualification summary: analysis=%s required_slots=%s "
                    "filled_slots=%s verified_slots=%s mandatory_team=%s verified_team=%s "
                    "role_fit=%s",
                    analysis.id, final_readiness.get("required_slots"),
                    final_readiness.get("filled_slots"), final_readiness.get("verified_slots"),
                    final_readiness.get("mandatory_team_conditions"),
                    final_readiness.get("verified_team_conditions"),
                    final_readiness.get("best_team_role_fit"),
                )
            return analysis
        except Exception as exc:
            await self.session.rollback()
            failed_analysis = await self.session.get(OpportunityAnalysis, analysis_id)
            if failed_analysis is not None:
                failed_analysis.status = AnalysisStatus.FAILED
                failed_analysis.error_message = str(exc)
                failed_analysis.completed_at = datetime.now(UTC)

            failed_opportunity = await self.get(opportunity_id)
            if not workflow_locked:
                failed_opportunity.status = OpportunityStatus.NEEDS_REVIEW

            await self.session.commit()
            if isinstance(exc, RequirementExtractionError):
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=(
                        "All configured AI providers are currently unavailable. "
                        "Please retry the analysis later."
                    ),
                ) from exc
            raise
        finally:
            if embedding_readiness is not None:
                embedding_readiness.cancel()
                await asyncio.gather(embedding_readiness, return_exceptions=True)

    async def _persist_extracted(
        self,
        opportunity: Opportunity,
        analysis: OpportunityAnalysis,
        extracted: ExtractedOpportunity,
        *,
        resume_job_id: uuid.UUID | None = None,
        retry_checkpoint: dict[str, object] | None = None,
    ) -> None:
        analysis.extracted_summary = extracted.summary
        metadata = extracted.model_dump(mode="json")
        if resume_job_id is not None:
            metadata["_resume_job_id"] = str(resume_job_id)
        if retry_checkpoint:
            metadata["_matching_checkpoint"] = retry_checkpoint
        analysis.extracted_metadata = metadata
        if extracted.title and (
            not opportunity.title
            or opportunity.title.lower().startswith("untitled")
            or opportunity.title.casefold().startswith("standard request for proposals")
        ):
            opportunity.title = extracted.title
        if extracted.client_name and not opportunity.client_name:
            opportunity.client_name = extracted.client_name
        if not self._valid_reference_number(opportunity.reference_number):
            opportunity.reference_number = None
        if extracted.reference_number and self._valid_reference_number(extracted.reference_number):
            if not opportunity.reference_number:
                opportunity.reference_number = extracted.reference_number
        if extracted.deadline_at and not opportunity.deadline_at:
            opportunity.deadline_at = extracted.deadline_at
        for index, role_data in enumerate(extracted.roles):
            role = OpportunityRole(
                organization_id=self.organization_id,
                opportunity_id=opportunity.id,
                analysis_id=analysis.id,
                title=role_data.title,
                description=role_data.description,
                quantity=role_data.quantity,
                is_mandatory=role_data.is_mandatory,
                sort_order=index,
            )
            self.repo.add(role)
            await self.session.flush()
            for requirement_data in role_data.requirements:
                normalized_value, normalized_values, normalized_operator = (
                    normalize_requirement_fields(requirement_data)
                )
                normalized_requirement_type = normalize_requirement_type(requirement_data)
                normalized_minimum_count = normalize_requirement_minimum_count(requirement_data)
                self.repo.add(
                    OpportunityRequirement(
                        organization_id=self.organization_id,
                        opportunity_id=opportunity.id,
                        analysis_id=analysis.id,
                        role_id=role.id,
                        requirement_type=normalized_requirement_type,
                        importance=requirement_data.importance,
                        label=requirement_data.label,
                        normalized_value=normalized_value,
                        values_json=normalized_values,
                        minimum_years=requirement_data.minimum_years,
                        minimum_count=normalized_minimum_count,
                        minimum_degree_level=requirement_data.minimum_degree_level,
                        operator=normalized_operator,
                        weight=requirement_data.weight,
                        evidence_required=requirement_data.evidence_required,
                        notes=requirement_data.notes,
                        source_excerpt=requirement_data.source_excerpt,
                    )
                )
        for team_req in extracted.team_requirements:
            self.repo.add(
                TeamRequirement(
                    organization_id=self.organization_id,
                    opportunity_id=opportunity.id,
                    analysis_id=analysis.id,
                    requirement_type=team_req.requirement_type,
                    importance=team_req.importance,
                    label=team_req.label,
                    normalized_value=team_req.normalized_value,
                    values_json=team_req.values,
                    minimum_count=team_req.minimum_count,
                    minimum_years=team_req.minimum_years,
                    operator=team_req.operator,
                    weight=team_req.weight,
                    source_excerpt=team_req.source_excerpt,
                )
            )
        await self.session.commit()

    @staticmethod
    def _save_diagnostic(
        analysis: OpportunityAnalysis, key: str, data: dict[str, object],
    ) -> None:
        metadata = dict(analysis.extracted_metadata or {})
        existing = metadata.get("_diagnostics")
        diagnostics = dict(existing) if isinstance(existing, dict) else {}
        diagnostics[key] = data
        metadata["_diagnostics"] = diagnostics
        analysis.extracted_metadata = metadata

    async def _run_matching(
        self, opportunity: Opportunity, analysis: OpportunityAnalysis,
        *, partial_review: bool = False,
        retry_checkpoint: dict[str, object] | None = None,
        resume_job_id: uuid.UUID | None = None,
        embedding_readiness: asyncio.Task[dict[str, object]] | None = None,
    ) -> None:
        profiles = await self.matching.load_profiles()
        profile_hash = (
            await run_in_threadpool(profile_fingerprint, profiles)
            if resume_job_id is not None else ""
        )
        prior_checkpoint = retry_checkpoint or {}
        saved_roles = prior_checkpoint.get("roles")
        role_checkpoints: dict[str, object] = (
            dict(saved_roles)
            if isinstance(saved_roles, dict) and prior_checkpoint.get("profiles") == profile_hash
            else {}
        )
        roles = await self.repo.roles(analysis.id)
        # SQLAlchemy autobegins on SELECT. End this read transaction before
        # CPU-heavy matching so PostgreSQL cannot kill it as idle-in-transaction.
        await self.session.commit()

        analysis_started = perf_counter()
        performance: list[dict[str, object]] = []
        index_started = perf_counter()
        rag_shadow_ready = False
        rag_roles: list[dict[str, object]] = []
        rag_report: dict[str, object] = {
            "enabled": self.settings.rag_shadow_enabled,
            "status": "disabled" if not self.settings.rag_shadow_enabled else "initializing",
            "profiles": len(profiles),
            "mode": "shadow",
            "roles": rag_roles,
        }
        embedding_key = self.settings.rag_embedding_api_key
        if not embedding_key and self.settings.rag_embedding_provider != "self_hosted":
            embedding_key = (
                get_settings().gemini_api_key
                if self.settings.rag_embedding_provider == "gemini"
                else get_settings().openai_api_key
            )
        if self.settings.rag_shadow_enabled:
            # Shadow index maintenance uses a separate transaction so failures
            # cannot interrupt opportunity analysis or matching.
            try:
                async with AsyncSessionLocal() as rag_session:
                    retriever = ConsultantEvidenceRetriever(rag_session, self.organization_id)
                    refreshed = 0
                    for offset in range(0, len(profiles), 12):
                        refreshed += await retriever.refresh(profiles[offset:offset + 12])
                        await rag_session.commit()
                    rag_shadow_ready = True
                    rag_report["status"] = "lexical"
                    rag_report["independently_labeled"] = False
                    rag_report["index_updates"] = refreshed
                    rag_report["backfill_mode"] = (
                        "independent" if self.settings.independent_backfill_enabled
                        else "per_analysis"
                    )
                    if embedding_key and not self.settings.independent_backfill_enabled:
                        try:
                            embedded = await asyncio.wait_for(
                                retriever.embed_missing(
                                    api_key=embedding_key,
                                    model=self.settings.rag_embedding_model,
                                    provider=self.settings.rag_embedding_provider,
                                    batch_size=self.settings.rag_embedding_batch_size,
                                    max_batches=(
                                        self.settings.rag_embedding_max_batches_per_analysis
                                    ),
                                ),
                                timeout=25.0,
                            )
                            rag_report["embedding_updates"] = embedded
                            logger.info("RAG shadow embeddings updated: count=%s", embedded)
                        except Exception:
                            # An embedding quota failure must never prevent lexical
                            # shadow measurements or the deterministic matching run.
                            embedding_key = None
                            rag_report["embedding_status"] = "unavailable"
                            logger.warning(
                                "RAG embedding unavailable; using lexical shadow retrieval",
                                exc_info=True,
                            )
                    rag_report["coverage"] = await retriever.coverage(
                        f"{self.settings.rag_embedding_provider}:"
                        f"{self.settings.rag_embedding_model}"
                    )
                    logger.info(
                        "RAG shadow evidence index refreshed: organization=%s records=%s",
                        self.organization_id, refreshed,
                    )
            except Exception:
                rag_report["status"] = "index_failed"
                rag_shadow_ready = False
                logger.exception("RAG shadow index failed; baseline matching remains active")

        self._save_diagnostic(analysis, "retrieval", rag_report)
        index_seconds = round(perf_counter() - index_started, 3)
        await self.session.commit()
        role_sets: list[RoleCandidateSet] = []
        role_candidate_counts: list[dict[str, object]] = []
        best_match_by_role: dict[uuid.UUID, CandidateMatch] = {}
        best_evaluation_by_role: dict[uuid.UUID, CandidateEvaluation] = {}
        requirements_by_role: dict[uuid.UUID, list[OpportunityRequirement]] = {}
        persisted_by_assignment: dict[tuple[object, uuid.UUID], CandidateMatch] = {}
        # With N slots, at most N-1 higher-ranked people can be occupied
        # elsewhere. Keep at least N choices to preserve feasible coverage.
        candidate_limit = max(
            self.settings.opportunity_max_candidates_per_role,
            sum(role.quantity for role in roles),
        )
        prune_threshold = max(candidate_limit * 2, candidate_limit + 1)
        consecutive_query_failures = 0

        for role in roles:
            requirements = await self.repo.requirements(role.id)
            requirements_by_role[role.id] = requirements
            if not any(
                req.importance != RequirementImportance.INFORMATIONAL for req in requirements
            ):
                # No qualifications means unknown, never a zero-requirement pass.
                self.repo.add(
                    CapabilityGap(
                        organization_id=self.organization_id,
                        opportunity_id=opportunity.id,
                        analysis_id=analysis.id,
                        role_id=role.id,
                        severity="warning",
                        label=f"Role requirements need review: {role.title}",
                        recommendation=(
                            "No assessable qualifications were extracted. Review the source "
                            "before ranking candidates for this role."
                        ),
                    )
                )
                await self.session.commit()
                continue
            await self.session.commit()

            evaluation_started = perf_counter()
            proof_groups = linked_proof_groups(requirements, analysis.source_snapshot or "")
            restored = (
                await restore_role(
                    self.session, self.organization_id, opportunity.id,
                    prior_checkpoint, profile_hash, role, requirements, profiles,
                    candidate_limit,
                )
                if profile_hash and prior_checkpoint else None
            )
            if restored is not None:
                await self.session.commit()
                logger.info("Resumed completed role matching: role=%s candidates=%s",
                            role.id, len(restored))
            evaluations: list[CandidateEvaluation] = restored if restored is not None else []
            # Pure evaluation uses already loaded ORM fields; no session access
            # inside the threadpool. Bound memory while keeping the event loop free.
            for offset in range(0, len(profiles) if restored is None else 0, 16):
                evaluations.extend(await run_in_threadpool(
                    self.matching.evaluate_batch,
                    profiles[offset:offset + 16], requirements, role.title, proof_groups,
                ))
                if len(evaluations) >= prune_threshold:
                    _retain_top_candidate_evaluations(evaluations, candidate_limit)

            _retain_top_candidate_evaluations(evaluations, candidate_limit)
            role_candidate_counts.append({
                "role": role.title,
                "quantity": role.quantity,
                "linked_proof_groups": len(set(proof_groups.values())),
                **{
                    state: sum(staffing_class(e) == state for e in evaluations)
                    for state in ("qualified", "verification", "partial", "unsupported")
                },
            })
            evaluation_seconds = round(perf_counter() - evaluation_started, 3)
            retrieval_started = perf_counter()
            if rag_shadow_ready:
                try:
                    query = " ".join(
                        [role.title]
                        + [
                            " ".join(
                                filter(
                                    None,
                                    [
                                        req.label,
                                        req.normalized_value,
                                        " ".join(req.values_json or []),
                                    ],
                                )
                            )
                            for req in requirements
                        ]
                    )
                    async with AsyncSessionLocal() as rag_session:
                        retriever = ConsultantEvidenceRetriever(
                            rag_session, self.organization_id
                        )
                        embedding = None
                        if (
                            embedding_key and consecutive_query_failures < 2
                            and shadow_query_ready(embedding_readiness, rag_report)
                        ):
                            try:
                                embedding = await asyncio.wait_for(
                                    retriever.embed_query(
                                        query,
                                        api_key=embedding_key,
                                        model=self.settings.rag_embedding_model,
                                        provider=self.settings.rag_embedding_provider,
                                    ),
                                    timeout=(
                                        25.0
                                        if self.settings.rag_embedding_provider == "self_hosted"
                                        else 15.0
                                    ),
                                )
                                consecutive_query_failures = 0
                            except Exception as exc:
                                consecutive_query_failures += 1
                                if permanent_query_failure(exc):
                                    embedding_key = None
                                logger.warning(
                                    "RAG query embedding unavailable for role=%s "
                                    "error_type=%s consecutive_failures=%s; "
                                    "continuing lexically",
                                    role.id, type(exc).__name__, consecutive_query_failures,
                                )
                        coverage = rag_report.get("coverage")
                        fraction = (
                            int(coverage.get("embedded_records", 0))
                            / max(1, int(coverage.get("records", 0)))
                            if isinstance(coverage, dict) else 0.0
                        )
                        lexical_hits, hits, semantic_hits = await asyncio.wait_for(
                            retriever.retrieve_comparison(
                                query,
                                limit=self.settings.rag_shadow_limit,
                                query_embedding=embedding,
                                embedding_model=(
                                    f"{self.settings.rag_embedding_provider}:"
                                    f"{self.settings.rag_embedding_model}"
                                ),
                                embedded_fraction=fraction,
                            ),
                            timeout=25,
                        )
                        baseline = [evaluation.person.id for evaluation in evaluations[:25]]
                        found, total = summarize_shadow_recall(
                            baseline, {hit.person_id for hit in hits}
                        )
                        lexical_found, _ = summarize_shadow_recall(
                            baseline, {hit.person_id for hit in lexical_hits}
                        )
                        coverage = rag_report.get("coverage")
                        vector_count = (
                            coverage.get("embedded_records", 0)
                            if isinstance(coverage, dict) else 0
                        )
                        semantic_used = bool(semantic_hits) and bool(vector_count)
                        if semantic_used:
                            rag_report["status"] = "hybrid"
                        eligible_ids = {
                            evaluation.person.id for evaluation in evaluations
                            if staffing_class(evaluation) == "qualified"
                        }
                        rag_roles.append({
                            "role": role.title,
                            "mode": "hybrid" if semantic_used else "lexical",
                            "baseline_top": total,
                            "retained": found,
                            "lexical_retained": lexical_found,
                            "retrieved": len(hits),
                            "fusion": "coverage_weighted_rrf",
                            "embedding_fraction": round(fraction, 4),
                            "semantic_only_retained": summarize_shadow_recall(
                                baseline, {hit.person_id for hit in semantic_hits}
                            )[0],
                            "role_id": str(role.id),
                            # Tenant-scoped IDs enable an independent reviewer to
                            # benchmark retrieval without copying CV text.
                            "benchmark": {
                                "lexical": [str(hit.person_id) for hit in lexical_hits[:50]],
                                "hybrid": [str(hit.person_id) for hit in hits[:50]],
                                "semantic": [str(hit.person_id) for hit in semantic_hits[:50]],
                            },
                            "weight_trials": [
                                {
                                    "max_semantic_weight": weight,
                                    "shortlists": shortlist_metrics(
                                        baseline,
                                        [hit.person_id for hit in lexical_hits],
                                        [hit.person_id for hit in fuse_rankings(
                                            lexical_hits, semantic_hits,
                                            limit=self.settings.rag_shadow_limit,
                                            embedded_fraction=fraction,
                                            max_semantic_weight=weight,
                                        )],
                                        eligible=eligible_ids,
                                        cutoffs=(10, 25),
                                    ),
                                    "ranking": [
                                        str(hit.person_id) for hit in fuse_rankings(
                                            lexical_hits, semantic_hits,
                                            limit=50, embedded_fraction=fraction,
                                            max_semantic_weight=weight,
                                        )
                                    ],
                                }
                                for weight in (0.0, 0.25, 0.5)
                            ],
                            "shortlists": shortlist_metrics(
                                baseline,
                                [hit.person_id for hit in lexical_hits],
                                [hit.person_id for hit in hits],
                                eligible=eligible_ids,
                                cutoffs=tuple(
                                    k for k in (10, 25, 50)
                                    if k <= self.settings.rag_shadow_limit
                                ),
                            ),
                        })
                        logger.info(
                            "RAG shadow comparison: opportunity=%s role=%s "
                            "baseline_top=%s retrieved=%s recall=%s/%s",
                            opportunity.id,
                            role.id,
                            total,
                            len(hits),
                            found,
                            total,
                        )
                except Exception:
                    rag_roles.append({"role": role.title, "mode": "failed"})
                    logger.exception(
                        "RAG shadow retrieval failed: opportunity=%s role=%s",
                        opportunity.id, role.id,
                    )
            retrieval_seconds = round(perf_counter() - retrieval_started, 3)
            persist_started = perf_counter()
            persisted: list[tuple[CandidateMatch, CandidateEvaluation]] = []
            requirement_rows: list[RequirementMatch] = []
            for rank, evaluation in enumerate(evaluations, start=1):
                match = CandidateMatch(
                    id=uuid.uuid4(),
                    organization_id=self.organization_id,
                    opportunity_id=opportunity.id,
                    analysis_id=analysis.id,
                    role_id=role.id,
                    person_id=evaluation.person.id,
                    score=evaluation.score,
                    mandatory_pass_rate=evaluation.mandatory_pass_rate,
                    preferred_pass_rate=evaluation.preferred_pass_rate,
                    mandatory_failed=evaluation.mandatory_failed,
                    rank=rank,
                    explanation=(
                        "No positive role evidence; not eligible for a staffing slot."
                        if staffing_class(evaluation) == "unsupported"
                        else "Mandatory criterion failed. Review the individual requirement."
                        if evaluation.mandatory_failed
                        else "No supporting evidence recognised for the mandatory domain."
                        if staffing_class(evaluation) == "partial"
                        else "Potential candidate; mandatory evidence needs verification."
                        if evaluation.mandatory_unverified
                        else "All recorded mandatory requirements satisfied."
                    ),
                )
                self.repo.add(match)
                for requirement in requirements:
                    result = evaluation.requirement_results[requirement.id]
                    requirement_rows.append(
                        RequirementMatch(
                            organization_id=self.organization_id,
                            candidate_match_id=match.id,
                            requirement_id=requirement.id,
                            status=result.status,
                            score=result.score,
                            evidence_json=[
                                {
                                    **item.as_json(),
                                    **({"supports_requirement": True}
                                       if result.relevant_unverified_evidence else {}),
                                }
                                for item in result.evidence
                            ],
                            explanation=result.explanation,
                        )
                    )
                persisted.append((match, evaluation))
                if staffing_class(evaluation) in {"qualified", "verification"}:
                    persisted_by_assignment[(role.id, evaluation.person.id)] = match
            # Parent IDs are allocated before insert; one batched flush for
            # all parents, then batch the child rows instead of N network flushes.
            await self.session.flush()
            self.session.add_all(requirement_rows)
            if persisted:
                best_evaluation_by_role[role.id] = persisted[0][1]
                best_match_by_role[role.id] = persisted[0][0]
            role_sets.append(
                RoleCandidateSet(
                    role.id,
                    role.title,
                    role.quantity,
                    [item[1] for item in persisted
                     if staffing_class(item[1]) in {"qualified", "verification"}],
                )
            )
            self._save_diagnostic(analysis, "retrieval", {
                **rag_report, "roles": list(rag_roles),
            })
            # Candidate rows, requirement evidence and compact checkpoint commit
            # together. The checkpoint references only durable rows in this tenant.
            if profile_hash:
                role_checkpoints[str(role.sort_order)] = {
                    "role_id": str(role.id),
                    "signature": role_fingerprint(role.title, requirements, candidate_limit),
                    "candidates": candidate_facts(evaluations),
                }
                metadata = dict(analysis.extracted_metadata or {})
                metadata["_matching_checkpoint"] = {
                    "version": CHECKPOINT_VERSION,
                    "profiles": profile_hash,
                    "roles": dict(role_checkpoints),
                }
                analysis.extracted_metadata = metadata
            await self.session.commit()
            row = {
                "role": role.title, "profiles": len(profiles),
                "retained": len(evaluations), "requirements": len(requirements),
                "resumed": restored is not None,
                "linked_proof_groups": len(set(proof_groups.values())),
                "evaluation_seconds": evaluation_seconds,
                "retrieval_seconds": retrieval_seconds,
                "persistence_seconds": round(perf_counter() - persist_started, 3),
            }
            performance.append(row)
            logger.info(
                "Matching stage timing: role=%s evaluate=%.3fs retrieval=%.3fs persist=%.3fs",
                role.id, evaluation_seconds, retrieval_seconds, row["persistence_seconds"],
            )
            self._save_diagnostic(analysis, "performance", {
                "index_seconds": index_seconds,
                "roles": list(performance),
                "elapsed_seconds": round(perf_counter() - analysis_started, 3),
            })
            await self.session.commit()

        self._save_diagnostic(analysis, "candidate_review", {
            "roles": role_candidate_counts,
        })
        await self.session.commit()
        if partial_review:
            # Do not produce a complete team or company readiness from an
            # incomplete mandatory-role definition set.
            analysis.readiness_score = None
            await self.session.commit()
            return
        analysis.status = AnalysisStatus.BUILDING_TEAM
        await self.session.commit()

        # Team score is the average role-fit score. Mandatory compliance is tracked
        # separately so an unresolved team-level item cannot silently rewrite 100% role
        # matches into an arbitrary 79% score.
        # Team optimization can be CPU-heavy. Run it in the thread pool so it
        # cannot monopolize the FastAPI event loop and trigger health-check timeouts.
        candidate_person_ids = {
            candidate.person.id for role_set in role_sets for candidate in role_set.candidates
        }
        profiles_by_person = {
            profile.person.id: profile
            for profile in profiles
            if profile.person.id in candidate_person_ids
        }
        profiles.clear()

        options = await run_in_threadpool(self.optimizer.build_credible, role_sets, None)
        required_slots = sum(role.quantity for role in role_sets)
        team_requirements = await self.repo.team_requirements(analysis.id)
        await self.session.commit()

        # Evaluate each person's collective requirements at most once, even
        # when the optimizer considers many overlapping team compositions.
        constraint_cache: dict[tuple[int, uuid.UUID], MatchStatus] = {}
        assessed_options: list[
            tuple[
                TeamOption,
                TeamConstraintAssessment,
                tuple[str, ...],
                tuple[str, ...],
            ]
        ] = []
        for option in options:
            team_assessment = await run_in_threadpool(
                self._assess_team_constraints,
                option.assignments, team_requirements, profiles_by_person,
                constraint_cache=constraint_cache,
            )
            role_failures = tuple(
                f"Vacant: {role.role_title} ({role.quantity - filled} slot(s))"
                for role in role_sets
                if (filled := sum(
                    item.role_id == role.role_id for item in option.assignments
                )) < role.quantity
            )
            role_unverified = tuple(
                f"{assignment.role_title}: {requirement.label}"
                for assignment in option.assignments
                for requirement in requirements_by_role[assignment.role_id]
                if requirement.importance == RequirementImportance.MANDATORY
                and assignment.candidate.requirement_results[requirement.id].status
                == MatchStatus.UNVERIFIED
            )
            assessed_options.append((option, team_assessment, role_failures, role_unverified))
            await asyncio.sleep(0)

        # Fully confirmed teams rank before teams needing verification, which rank before
        # teams with a confirmed mandatory gap. Role-fit score breaks ties.
        assessed_options.sort(
            key=lambda item: (
                not item[2] and not item[3] and item[1].fully_satisfied,
                sum(not a.candidate.mandatory_unverified for a in item[0].assignments),
                len(item[0].assignments),
                -len(item[1].confirmed_gap_labels),
                -len(item[3]) - len(item[1].unverified_labels),
                sum(evidence_rank_score(a.candidate) for a in item[0].assignments),
                item[0].score,
            ),
            reverse=True,
        )
        # Do not present weaker, needlessly vacant options just to reach a quota.
        if assessed_options:
            primary = assessed_options[0]
            best_verified = sum(
                not a.candidate.mandatory_unverified for a in primary[0].assignments
            )
            best_filled = len(primary[0].assignments)
            # Preserve verified-first ranking. Also expose the best wider
            # staffing plan when it requires additional proof.
            widest = max(assessed_options, key=lambda row: len(row[0].assignments))
            assessed_options = [
                item for item in assessed_options
                if len(item[0].assignments) == best_filled
                and sum(not a.candidate.mandatory_unverified
                        for a in item[0].assignments) == best_verified
            ]
            if len(widest[0].assignments) > best_filled:
                assessed_options.insert(1, widest)
        # Prefer genuinely different alternatives instead of three near-identical teams.
        # A useful alternative should change at least two role assignments when the search
        # space permits it; if not, fill the remaining slots with the next best options.
        option_limit = self.settings.opportunity_default_team_options
        diversified: list[
            tuple[
                TeamOption,
                TeamConstraintAssessment,
                tuple[str, ...],
                tuple[str, ...],
            ]
        ] = []

        def option_signature(
            item: tuple[
                TeamOption,
                TeamConstraintAssessment,
                tuple[str, ...],
                tuple[str, ...],
            ],
        ) -> tuple[object, ...]:
            return tuple(
                (assignment.role_id, assignment.candidate.person.id)
                for assignment in item[0].assignments
            )

        for candidate in assessed_options:
            signature = option_signature(candidate)
            if not diversified or len(signature) > len(diversified[0][0].assignments):
                diversified.append(candidate)
            else:
                sufficiently_different = all(
                    len(set(signature) ^ set(option_signature(existing))) >= 4
                    for existing in diversified
                )
                if sufficiently_different:
                    diversified.append(candidate)
            if len(diversified) >= option_limit:
                break

        if len(diversified) < option_limit:
            for candidate in assessed_options:
                if candidate in diversified:
                    continue
                diversified.append(candidate)
                if len(diversified) >= option_limit:
                    break
        assessed_options = diversified

        current_diagnostics = (analysis.extracted_metadata or {}).get("_diagnostics")
        source_report = (
            current_diagnostics.get("source") if isinstance(current_diagnostics, dict) else None
        )
        source_review_required = bool(
            isinstance(source_report, dict)
            and (
                source_report.get("mandatory_review") or source_report.get("missing_role_headings")
            )
        )
        best_team_assessment: TeamConstraintAssessment | None = None
        for index, (
            option,
            team_assessment,
            role_failures,
            role_unverified,
        ) in enumerate(assessed_options, start=1):
            if index == 1:
                best_team_assessment = team_assessment

            confirmed_issues = (*role_failures, *team_assessment.confirmed_gap_labels)
            verification_issues = (*role_unverified, *team_assessment.unverified_labels)

            full_team = len(option.assignments) == required_slots
            compliant = (
                full_team and option.mandatory_constraints_satisfied
                and team_assessment.fully_satisfied and not role_unverified
                and not source_review_required
            )
            explanation = (
                f"{len(option.assignments)} of {required_slots} positions filled with "
                "evidence-supported candidates."
            )
            if confirmed_issues:
                explanation += " Outstanding staffing or team gaps: " + "; ".join(
                    confirmed_issues
                ) + "."
            if verification_issues:
                explanation += " Mandatory evidence needs verification: " + "; ".join(
                    verification_issues
                ) + "."
            if source_review_required:
                explanation += " Mandatory source requirements still need verification."
            if compliant:
                explanation += " All extracted mandatory role and team requirements confirmed."
            else:
                explanation += " Planning option only; not a submission-ready team."

            team = RecommendedTeam(
                organization_id=self.organization_id,
                opportunity_id=opportunity.id,
                analysis_id=analysis.id,
                name=(
                    f"Recommended Team {index}" if compliant
                    else f"Potential Team Configuration {index}"
                ),
                score=option.score,
                mandatory_constraints_satisfied=compliant,
                explanation=explanation,
            )
            self.repo.add(team)
            await self.session.flush()
            for assignment in option.assignments:
                candidate_match = persisted_by_assignment.get(
                    (assignment.role_id, assignment.candidate.person.id)
                )

                if candidate_match is None:
                    continue

                self.repo.add(
                    RecommendedTeamMember(
                        organization_id=self.organization_id,
                        team_id=team.id,
                        role_id=assignment.role_id,
                        person_id=assignment.candidate.person.id,
                        candidate_match_id=candidate_match.id,
                        assignment_score=float(candidate_match.score),
                    )
                )

        for role in roles:
            best = best_match_by_role.get(role.id)
            best_evaluation = best_evaluation_by_role.get(role.id)
            role_requirements = requirements_by_role.get(role.id, [])
            if not role_requirements:
                continue

            failed_labels: list[str] = []
            verification_labels: list[str] = []
            if best_evaluation is not None:
                for requirement in role_requirements:
                    if requirement.importance != RequirementImportance.MANDATORY:
                        continue
                    if requirement.id not in best_evaluation.requirement_results:
                        continue
                    gap_result = best_evaluation.requirement_results[requirement.id]
                    if gap_result.status in {MatchStatus.MISSING, MatchStatus.PARTIAL}:
                        failed_labels.append(requirement.label)
                    elif gap_result.status == MatchStatus.UNVERIFIED:
                        verification_labels.append(requirement.label)

            selected = [
                member.candidate for member in assessed_options[0][0].assignments
                if member.role_id == role.id
            ] if assessed_options else []
            eligible_count = sum(key[0] == role.id for key in persisted_by_assignment)
            logger.info(
                "Staffing audit: analysis=%s role=%s required=%s eligible=%s filled=%s "
                "verified=%s top_failed=%s top_unverified=%s",
                analysis.id, role.id, role.quantity, eligible_count, len(selected),
                sum(not member.mandatory_unverified for member in selected),
                len(failed_labels), len(verification_labels),
            )
            if best is None or best.mandatory_failed:
                detail = (
                    "; ".join(failed_labels[:3])
                    or "No internal candidate fully satisfies the role."
                )
                self.repo.add(
                    CapabilityGap(
                        organization_id=self.organization_id,
                        opportunity_id=opportunity.id,
                        analysis_id=analysis.id,
                        role_id=role.id,
                        severity="critical" if role.is_mandatory else "warning",
                        label=f"Mandatory qualification not established for {role.title}",
                        best_candidate_person_id=best.person_id if best else None,
                        best_candidate_score=best.score if best else None,
                        recommendation=(
                            f"Recorded requirement gap(s): {detail} Review the supporting "
                            "evidence before considering external recruitment, subcontracting, "
                            "or partner capability."
                        ),
                    )
                )
            elif best_evaluation is not None and best_evaluation.mandatory_unverified:
                detail = "; ".join(verification_labels[:3]) or "Mandatory evidence needs review."
                self.repo.add(
                    CapabilityGap(
                        organization_id=self.organization_id,
                        opportunity_id=opportunity.id,
                        analysis_id=analysis.id,
                        role_id=role.id,
                        severity="warning",
                        label=f"Candidate evidence needs verification for {role.title}",
                        best_candidate_person_id=best.person_id,
                        best_candidate_score=best.score,
                        recommendation=(
                            f"Verification required: {detail} Do not treat missing database "
                            "evidence as a confirmed qualification failure; verify the "
                            "supporting documents and rerun the analysis if evidence changes."
                        ),
                    )
                )

        if best_team_assessment is not None:
            for label in best_team_assessment.confirmed_gap_labels:
                self.repo.add(
                    CapabilityGap(
                        organization_id=self.organization_id,
                        opportunity_id=opportunity.id,
                        analysis_id=analysis.id,
                        role_id=None,
                        severity="critical",
                        label=f"Team requirement not met: {label}",
                        best_candidate_person_id=None,
                        best_candidate_score=None,
                        recommendation=(
                            "Review the explicit team-level requirement and adjust the "
                            "recommended composition or source evidence."
                        ),
                    )
                )
            for label in best_team_assessment.unverified_labels:
                self.repo.add(
                    CapabilityGap(
                        organization_id=self.organization_id,
                        opportunity_id=opportunity.id,
                        analysis_id=analysis.id,
                        role_id=None,
                        severity="warning",
                        label=f"Team requirement needs verification: {label}",
                        best_candidate_person_id=None,
                        best_candidate_score=None,
                        recommendation=(
                            "This is not a confirmed capability gap. Review the available "
                            "evidence for the team-level requirement."
                        ),
                    )
                )

        # Readiness measures verified mandatory role slots and collective
        # conditions, not the average of independent role-fit rankings.
        mandatory_team = sum(
            req.importance == RequirementImportance.MANDATORY for req in team_requirements
        )
        if assessed_options:
            option, assessment, _, _ = assessed_options[0]
            filled_slots = len(option.assignments)
            verified_slots = sum(
                not item.candidate.mandatory_failed and not item.candidate.mandatory_unverified
                for item in option.assignments
            )
            verified_team = max(
                0, mandatory_team - len(assessment.confirmed_gap_labels)
                - len(assessment.unverified_labels),
            )
            team_fit: float | None = option.score
        else:
            eligible_sets = credible_role_sets(role_sets)
            filled_slots = len(await run_in_threadpool(distinct_assignments, eligible_sets))
            verified_slots = len(await run_in_threadpool(
                distinct_assignments, eligible_sets, verified_only=True,
            ))
            verified_team = 0
            team_fit = None
        denominator = required_slots + mandatory_team
        readiness = (
            round(100 * (verified_slots + verified_team) / denominator, 2)
            if denominator else None
        )
        metadata = analysis.extracted_metadata or {}
        diagnostics = metadata.get("_diagnostics")
        source_review = diagnostics.get("source") if isinstance(diagnostics, dict) else None
        source_pending = bool(
            isinstance(source_review, dict)
            and (
                source_review.get("mandatory_review")
                or source_review.get("missing_role_headings")
            )
        )
        analysis.readiness_score = None if source_pending else readiness
        self._save_diagnostic(analysis, "readiness", {
            "method": "evidence_supported_staffing_v2",
            "required_slots": required_slots,
            "filled_slots": filled_slots,
            "verified_slots": verified_slots,
            "mandatory_team_conditions": mandatory_team,
            "verified_team_conditions": verified_team,
            "best_team_role_fit": team_fit,
            "source_review_pending": source_pending,
            "candidate_pool_limit_per_role": candidate_limit,
            "candidate_counts": role_candidate_counts,
            "complete_team_found": filled_slots == required_slots and required_slots > 0,
        })
        if filled_slots < required_slots:
            self.repo.add(CapabilityGap(
                organization_id=self.organization_id,
                opportunity_id=opportunity.id,
                analysis_id=analysis.id,
                role_id=None,
                severity="critical",
                label="Insufficient evidence-supported consultants for the complete team",
                recommendation=(
                    f"Only {filled_slots} of {required_slots} slots can be assigned to "
                    "different evidence-supported consultants in the retained candidate pool. "
                    "Review partial candidates, documentary evidence or external staffing."
                ),
            ))
        await self.session.commit()

    def _assess_team_constraints(
        self,
        assignments: list[TeamAssignment],
        requirements: list[TeamRequirement],
        profiles_by_person: dict[uuid.UUID, PersonProfile],
        *, constraint_cache: dict[tuple[int, uuid.UUID], MatchStatus] | None = None,
    ) -> TeamConstraintAssessment:
        confirmed_gaps: list[str] = []
        unverified: list[str] = []

        for requirement_index, requirement in enumerate(requirements):
            if requirement.importance != RequirementImportance.MANDATORY:
                continue

            proxy = SimpleNamespace(
                id=uuid.uuid4(),
                requirement_type=requirement.requirement_type,
                importance=requirement.importance,
                label=requirement.label,
                normalized_value=requirement.normalized_value,
                values_json=requirement.values_json,
                minimum_years=requirement.minimum_years,
                minimum_count=None,
                minimum_degree_level=None,
                operator=requirement.operator,
                weight=requirement.weight,
                evidence_required=False,
            )

            matched_count = 0
            unverified_count = 0
            for assignment in assignments:
                profile = profiles_by_person.get(assignment.candidate.person.id)
                if profile is None:
                    unverified_count += 1
                    continue

                cache_key = (requirement_index, assignment.candidate.person.id)
                result_status = (
                    constraint_cache.get(cache_key) if constraint_cache is not None else None
                )
                if result_status is None:
                    result_status = self.matching.evaluate_requirement(profile, proxy).status
                    if constraint_cache is not None:
                        constraint_cache[cache_key] = result_status
                if result_status == MatchStatus.MATCHED:
                    matched_count += 1
                elif result_status == MatchStatus.UNVERIFIED:
                    unverified_count += 1

            needed = max(requirement.minimum_count or 1, 1)
            if matched_count >= needed:
                continue

            # Unknown evidence is not proof of non-compliance. Only call this a
            # confirmed gap when even the unverified members could not satisfy the count.
            if matched_count + unverified_count >= needed:
                unverified.append(requirement.label)
            else:
                confirmed_gaps.append(requirement.label)

        return TeamConstraintAssessment(
            fully_satisfied=not confirmed_gaps and not unverified,
            needs_verification=bool(unverified),
            confirmed_gap_labels=tuple(confirmed_gaps),
            unverified_labels=tuple(unverified),
        )

    async def analysis(self, opportunity_id: uuid.UUID) -> OpportunityAnalysis:
        await self.get(opportunity_id)
        await self._recover_stale_analysis(opportunity_id)
        item = await self.repo.latest_analysis(opportunity_id)
        if item is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No analysis found")
        return item

    async def analysis_roles(self, opportunity_id: uuid.UUID) -> list[OpportunityRole]:
        analysis = await self.analysis(opportunity_id)
        return await self.repo.roles(analysis.id)

    async def role_matches(
        self,
        opportunity_id: uuid.UUID,
        role_id: uuid.UUID,
    ) -> list[CandidateMatch]:
        analysis = await self.analysis(opportunity_id)
        role = await self.session.scalar(
            select(OpportunityRole).where(
                OpportunityRole.id == role_id,
                OpportunityRole.analysis_id == analysis.id,
                OpportunityRole.organization_id == self.organization_id,
            )
        )
        if role is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Role not found")
        return await self.repo.candidate_matches(role_id)

    async def teams(self, opportunity_id: uuid.UUID) -> list[RecommendedTeam]:
        analysis = await self.analysis(opportunity_id)
        return await self.repo.teams(analysis.id)

    async def gaps(self, opportunity_id: uuid.UUID) -> list[CapabilityGap]:
        analysis = await self.analysis(opportunity_id)
        return await self.repo.gaps(analysis.id)
