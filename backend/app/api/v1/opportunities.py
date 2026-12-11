import uuid
from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile, status

from app.api.dependencies import ActiveMembership, CurrentUser, SessionDep
from app.models.enums import MembershipRole
from app.models.opportunity import (
    CapabilityGap,
    Opportunity,
    OpportunityAnalysis,
    OpportunityRequirement,
    OpportunitySource,
    RequirementMatch,
)
from app.models.opportunity_enums import (
    AnalysisStatus,
    MatchStatus,
    OpportunitySourceType,
    RequirementImportance,
    RequirementType,
)
from app.models.person import Person
from app.schemas.opportunity import (
    AnalysisResponse,
    CandidateMatchResponse,
    CapabilityGapResponse,
    MandatoryFindingResponse,
    OpportunityCreate,
    OpportunityIntakeResponse,
    OpportunityResponse,
    OpportunitySourceResponse,
    OpportunityUpdate,
    RecommendedTeamMemberResponse,
    RecommendedTeamResponse,
    RequirementMatchResponse,
    RequirementResponse,
    RoleResponse,
    SourceTextCreate,
    SourceUrlCreate,
    StaffingVacancyResponse,
    TextIntakeCreate,
    UrlIntakeCreate,
)
from app.services.ai_jobs import AIJobQueueFull, AIJobService
from app.services.consultant_retrieval import ConsultantEvidenceRetriever
from app.services.matching import requires_domain_evidence
from app.services.opportunities import OpportunityService

router = APIRouter(prefix="/opportunities", tags=["opportunities"])
WRITE_ROLES = {
    MembershipRole.OWNER,
    MembershipRole.ADMIN,
    MembershipRole.MANAGER,
    MembershipRole.DATA_ENTRY,
}
MANAGEMENT_ROLES = {
    MembershipRole.OWNER,
    MembershipRole.ADMIN,
    MembershipRole.MANAGER,
}


def require_write_access(membership: ActiveMembership) -> None:
    if membership.role not in WRITE_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Write access is required")


def require_management_access(membership: ActiveMembership) -> None:
    if membership.role not in MANAGEMENT_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Management access is required")


def service(
    session: SessionDep,
    membership: ActiveMembership,
    user: CurrentUser,
) -> OpportunityService:
    return OpportunityService(session, membership.organization_id, user.id)


@router.get("", response_model=list[OpportunityResponse])
async def list_opportunities(
    membership: ActiveMembership, user: CurrentUser, session: SessionDep
) -> list[Opportunity]:
    return await service(session, membership, user).list_opportunities()


@router.post("", response_model=OpportunityResponse, status_code=status.HTTP_201_CREATED)
async def create_opportunity(
    data: OpportunityCreate,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> Opportunity:
    require_write_access(membership)
    return await service(session, membership, user).create(data)


@router.post(
    "/intake/url",
    response_model=OpportunityIntakeResponse,
    status_code=status.HTTP_201_CREATED,
)
async def intake_url(
    data: UrlIntakeCreate,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> OpportunityIntakeResponse:
    require_write_access(membership)
    svc = service(session, membership, user)
    opportunity = await svc.create(
        OpportunityCreate(
            title=data.title or "Untitled opportunity",
            client_name=data.client_name,
            source_url=data.url,
        )
    )
    source = await svc.add_url_source(opportunity.id, str(data.url))
    await session.refresh(opportunity)
    return OpportunityIntakeResponse(
        opportunity=OpportunityResponse.model_validate(opportunity),
        source=OpportunitySourceResponse.model_validate(source),
    )


@router.post(
    "/intake/text",
    response_model=OpportunityIntakeResponse,
    status_code=status.HTTP_201_CREATED,
)
async def intake_text(
    data: TextIntakeCreate,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> OpportunityIntakeResponse:
    require_write_access(membership)
    svc = service(session, membership, user)
    opportunity = await svc.create(
        OpportunityCreate(
            title=data.title or "Untitled opportunity",
            client_name=data.client_name,
            source_url=data.source_url,
        )
    )
    source = await svc.add_text_source(
        opportunity.id,
        data.text,
        OpportunitySourceType.PASTED_TEXT,
        str(data.source_url) if data.source_url else None,
    )
    await session.refresh(opportunity)
    return OpportunityIntakeResponse(
        opportunity=OpportunityResponse.model_validate(opportunity),
        source=OpportunitySourceResponse.model_validate(source),
    )


@router.post(
    "/intake/file",
    response_model=OpportunityIntakeResponse,
    status_code=status.HTTP_201_CREATED,
)
async def intake_file(
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
    file: Annotated[UploadFile, File()],
    title: Annotated[str | None, Form()] = None,
    client_name: Annotated[str | None, Form()] = None,
) -> OpportunityIntakeResponse:
    require_write_access(membership)
    svc = service(session, membership, user)
    opportunity = await svc.create(
        OpportunityCreate(
            title=title or "Untitled opportunity",
            client_name=client_name,
        )
    )
    source = await svc.add_upload_source(
        opportunity.id,
        file,
        file.filename or "source",
        file.content_type,
    )
    await session.refresh(opportunity)
    return OpportunityIntakeResponse(
        opportunity=OpportunityResponse.model_validate(opportunity),
        source=OpportunitySourceResponse.model_validate(source),
    )


@router.get("/{opportunity_id}", response_model=OpportunityResponse)
async def get_opportunity(
    opportunity_id: uuid.UUID,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> Opportunity:
    return await service(session, membership, user).get(opportunity_id)


@router.patch("/{opportunity_id}", response_model=OpportunityResponse)
async def update_opportunity(
    opportunity_id: uuid.UUID,
    data: OpportunityUpdate,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> Opportunity:
    if data.status is not None:
        require_management_access(membership)
    else:
        require_write_access(membership)
    return await service(session, membership, user).update(opportunity_id, data)


@router.post(
    "/{opportunity_id}/teams/{team_id}/select",
    response_model=OpportunityResponse,
)
async def select_team(
    opportunity_id: uuid.UUID,
    team_id: uuid.UUID,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> Opportunity:
    require_management_access(membership)
    return await service(session, membership, user).select_team(opportunity_id, team_id)


@router.post("/{opportunity_id}/sources/text", status_code=status.HTTP_201_CREATED)
async def add_text_source(
    opportunity_id: uuid.UUID,
    data: SourceTextCreate,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> dict[str, str]:
    require_write_access(membership)
    source = await service(session, membership, user).add_text_source(
        opportunity_id,
        data.text,
        data.source_type,
        str(data.source_url) if data.source_url else None,
    )
    return {"id": str(source.id), "status": "stored"}


@router.post("/{opportunity_id}/sources/url", status_code=status.HTTP_201_CREATED)
async def add_url_source(
    opportunity_id: uuid.UUID,
    data: SourceUrlCreate,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> dict[str, str]:
    require_write_access(membership)
    source = await service(session, membership, user).add_url_source(opportunity_id, str(data.url))
    return {"id": str(source.id), "status": "stored"}


@router.post("/{opportunity_id}/sources/file", status_code=status.HTTP_201_CREATED)
async def add_file_source(
    opportunity_id: uuid.UUID,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
    file: Annotated[UploadFile, File()],
) -> dict[str, str]:
    require_write_access(membership)
    source = await service(session, membership, user).add_upload_source(
        opportunity_id,
        file,
        file.filename or "source",
        file.content_type,
    )
    return {"id": str(source.id), "status": "stored"}


@router.get(
    "/{opportunity_id}/sources",
    response_model=list[OpportunitySourceResponse],
)
async def list_sources(
    opportunity_id: uuid.UUID,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> list[OpportunitySource]:
    return await service(session, membership, user).sources(opportunity_id)


@router.get("/{opportunity_id}/sources/{source_id}/download")
async def download_source(
    opportunity_id: uuid.UUID,
    source_id: uuid.UUID,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> Response:
    svc = service(session, membership, user)
    source = await svc.source(
        opportunity_id,
        source_id,
    )

    if not source.storage_path:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "This source has no stored snapshot",
        )

    try:
        content = await svc.source_storage.read(source.storage_path)
    except FileNotFoundError as exc:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Stored source snapshot is missing",
        ) from exc

    filename = source.original_filename or source.stored_filename or "source"
    safe_filename = filename.replace('"', "").replace("\r", "").replace("\n", "")

    return Response(
        content=content,
        media_type=(source.mime_type or "application/octet-stream"),
        headers={"Content-Disposition": (f'attachment; filename="{safe_filename}"')},
    )


@router.delete(
    "/{opportunity_id}/sources/{source_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_source(
    opportunity_id: uuid.UUID,
    source_id: uuid.UUID,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> None:
    require_write_access(membership)
    await service(session, membership, user).delete_source(opportunity_id, source_id)


@router.post(
    "/{opportunity_id}/analyze/start",
    status_code=status.HTTP_202_ACCEPTED,
)
async def start_opportunity_analysis(
    opportunity_id: uuid.UUID,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
    resume_version: int | None = None,
    reuse_analysis_version: int | None = None,
) -> dict[str, object]:
    """Start analysis without keeping the browser request open for the AI work."""
    require_write_access(membership)
    svc = service(session, membership, user)
    opportunity = await svc.get(opportunity_id)
    sources = await svc.sources(opportunity_id)
    has_readable_source = any((source.raw_text or "").strip() for source in sources) or bool(
        (opportunity.description or "").strip()
    )
    if not has_readable_source:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Add a readable source before analysis",
        )

    latest = await svc.repo.latest_analysis(opportunity_id)
    if reuse_analysis_version is not None:
        source_text = "\n\n".join(source.raw_text or "" for source in reversed(sources)).strip()
        source_text = source_text or opportunity.description or ""
        if (
            latest is None
            or latest.version != reuse_analysis_version
            or latest.status not in {AnalysisStatus.NEEDS_REVIEW, AnalysisStatus.COMPLETE}
            or latest.source_snapshot != source_text
        ):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "The saved requirements have changed. Re-analyze the source instead.",
            )
    active_statuses = {
        AnalysisStatus.QUEUED,
        AnalysisStatus.FETCHING,
        AnalysisStatus.EXTRACTING,
        AnalysisStatus.ANALYZING,
        AnalysisStatus.MATCHING,
        AnalysisStatus.BUILDING_TEAM,
    }

    if (
        resume_version is not None
        and latest is not None
        and latest.version >= resume_version
        and latest.status not in active_statuses
    ):
        return {
            "status": latest.status.value,
            "opportunity_id": str(opportunity_id),
            "target_version": latest.version,
        }

    target_version = (
        latest.version
        if latest is not None and latest.status in active_statuses
        else (latest.version if latest is not None else 0) + 1
    )

    try:
        enqueued = await AIJobService(
            session,
            membership.organization_id,
            user.id,
        ).enqueue_opportunity(
            opportunity_id=opportunity_id,
            reuse_analysis_version=reuse_analysis_version,
        )
    except AIJobQueueFull as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
            headers={"Retry-After": "15"},
        ) from exc

    return {
        "status": "queued" if enqueued.created else "running",
        "opportunity_id": str(opportunity_id),
        "target_version": target_version,
        "job_id": str(enqueued.job.id),
    }


@router.post("/{opportunity_id}/analyze", response_model=AnalysisResponse)
async def analyze_opportunity(
    opportunity_id: uuid.UUID,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
    reuse_analysis_version: int | None = None,
) -> OpportunityAnalysis:
    require_write_access(membership)
    return await service(session, membership, user).analyze(
        opportunity_id, reuse_analysis_version=reuse_analysis_version
    )


@router.get("/{opportunity_id}/analysis", response_model=AnalysisResponse)
async def latest_analysis(
    opportunity_id: uuid.UUID,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> OpportunityAnalysis:
    return await service(session, membership, user).analysis(opportunity_id)


@router.get("/{opportunity_id}/roles", response_model=list[RoleResponse])
async def roles(
    opportunity_id: uuid.UUID,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> list[RoleResponse]:
    svc = service(session, membership, user)
    role_rows = await svc.analysis_roles(opportunity_id)
    output: list[RoleResponse] = []
    for role in role_rows:
        reqs = await svc.repo.requirements(role.id)
        output.append(
            RoleResponse(
                id=role.id,
                created_at=role.created_at,
                updated_at=role.updated_at,
                opportunity_id=role.opportunity_id,
                analysis_id=role.analysis_id,
                title=role.title,
                description=role.description,
                quantity=role.quantity,
                is_mandatory=role.is_mandatory,
                sort_order=role.sort_order,
                requirements=[RequirementResponse.model_validate(req) for req in reqs],
            )
        )
    return output



def _finding_reason(
    requirement: OpportunityRequirement, result: RequirementMatch | None,
) -> str:
    if result is None:
        return "Not assessed"
    explanation = (result.explanation or "").lower()
    if result.status == MatchStatus.UNVERIFIED:
        if requirement.requirement_type == RequirementType.DOCUMENT or (
            "document" in explanation and ("link" in explanation or "verify" in explanation)
        ):
            return "Documentary evidence needed"
        if not result.evidence_json:
            return "Qualification not established"
        if "date" in explanation or "duration" in explanation or "years" in explanation:
            return "Duration or scope needs verification"
        return "Relevant evidence needs review"
    if result.status == MatchStatus.PARTIAL and (
        "years" in explanation or "duration" in explanation
    ):
        return "Recorded duration below threshold"
    return "Recorded qualification gap"


def _staffing_details(
    requirements: list[OpportunityRequirement],
    matches: list[RequirementMatch],
) -> tuple[str, list[MandatoryFindingResponse]]:
    by_id = {match.requirement_id: match for match in matches}
    findings: list[MandatoryFindingResponse] = []
    supported = False
    domain_required = any(requires_domain_evidence(req) for req in requirements)
    domain_supported = False
    for requirement in requirements:
        result = by_id.get(requirement.id)
        if requirement.importance == RequirementImportance.INFORMATIONAL:
            continue
        if result is not None and result.evidence_json and (
            result.status in {MatchStatus.MATCHED, MatchStatus.PARTIAL}
            or any(item.get("supports_requirement") is True for item in result.evidence_json)
        ):
            supported = True
            if requires_domain_evidence(requirement):
                domain_supported = True
        if requirement.importance != RequirementImportance.MANDATORY:
            continue
        if result is None or result.status != MatchStatus.MATCHED:
            findings.append(MandatoryFindingResponse(
                label=requirement.label,
                status=result.status if result else MatchStatus.UNVERIFIED,
                explanation=result.explanation if result else "No assessment recorded.",
                reason=_finding_reason(requirement, result),
            ))
    if not supported:
        return "unsupported", findings
    if (domain_required and not domain_supported) or any(
        item.status in {MatchStatus.MISSING, MatchStatus.PARTIAL} for item in findings
    ):
        return "partial", findings
    return ("verification" if findings else "qualified"), findings


@router.get("/{opportunity_id}/retrieval-coverage")
async def retrieval_coverage(
    opportunity_id: uuid.UUID,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> dict[str, object]:
    svc = service(session, membership, user)
    await svc.get(opportunity_id)
    config = svc.settings
    if not config.rag_shadow_enabled:
        return {"enabled": False}
    if session.bind is None or session.bind.dialect.name != "postgresql":
        return {"enabled": True, "available": False}
    model = f"{config.rag_embedding_provider}:{config.rag_embedding_model}"
    coverage = await ConsultantEvidenceRetriever(
        session, membership.organization_id,
    ).coverage(model)
    return {
        "enabled": True, "available": True,
        "independent_backfill": config.independent_backfill_enabled,
        "coverage": coverage,
    }


@router.get(
    "/{opportunity_id}/roles/{role_id}/matches",
    response_model=list[CandidateMatchResponse],
)
async def role_matches(
    opportunity_id: uuid.UUID,
    role_id: uuid.UUID,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> list[CandidateMatchResponse]:
    svc = service(session, membership, user)
    matches = await svc.role_matches(opportunity_id, role_id)
    requirements = await svc.repo.requirements(role_id)
    output: list[CandidateMatchResponse] = []
    for match in matches:
        person = await session.get(Person, match.person_id)
        req_matches = await svc.repo.requirement_matches(match.id)
        staffing_status, findings = _staffing_details(requirements, req_matches)
        output.append(
            CandidateMatchResponse(
                id=match.id,
                created_at=match.created_at,
                updated_at=match.updated_at,
                role_id=match.role_id,
                person_id=match.person_id,
                score=match.score,
                mandatory_pass_rate=match.mandatory_pass_rate,
                preferred_pass_rate=match.preferred_pass_rate,
                mandatory_failed=match.mandatory_failed,
                rank=match.rank,
                explanation=match.explanation,
                person_name=person.display_name if person else None,
                professional_title=person.professional_title if person else None,
                staffing_status=staffing_status,
                mandatory_findings=findings,
                requirement_matches=[
                    RequirementMatchResponse.model_validate(item) for item in req_matches
                ],
            )
        )
    return output


@router.get("/{opportunity_id}/teams", response_model=list[RecommendedTeamResponse])
async def teams(
    opportunity_id: uuid.UUID,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> list[RecommendedTeamResponse]:
    svc = service(session, membership, user)
    team_rows = await svc.teams(opportunity_id)
    roles_by_id = {role.id: role for role in await svc.analysis_roles(opportunity_id)}
    requirements_by_role = {
        role_id: await svc.repo.requirements(role_id) for role_id in roles_by_id
    }
    required_slots = sum(role.quantity for role in roles_by_id.values())
    output: list[RecommendedTeamResponse] = []
    for team in team_rows:
        members = await svc.repo.team_members(team.id)
        member_output: list[RecommendedTeamMemberResponse] = []
        for member in members:
            person = await session.get(Person, member.person_id)
            role = roles_by_id.get(member.role_id)
            req_matches = await svc.repo.requirement_matches(member.candidate_match_id)
            staffing_status, findings = _staffing_details(
                requirements_by_role.get(member.role_id, []), req_matches,
            )
            member_output.append(
                RecommendedTeamMemberResponse(
                    id=member.id,
                    created_at=member.created_at,
                    updated_at=member.updated_at,
                    role_id=member.role_id,
                    person_id=member.person_id,
                    candidate_match_id=member.candidate_match_id,
                    assignment_score=member.assignment_score,
                    person_name=person.display_name if person else None,
                    role_title=role.title if role else None,
                    staffing_status=staffing_status,
                    mandatory_findings=findings,
                )
            )
        output.append(
            RecommendedTeamResponse(
                id=team.id,
                created_at=team.created_at,
                updated_at=team.updated_at,
                analysis_id=team.analysis_id,
                name=team.name,
                status=team.status,
                score=team.score,
                mandatory_constraints_satisfied=team.mandatory_constraints_satisfied,
                explanation=team.explanation,
                members=member_output,
                required_slots=required_slots,
                vacancies=[
                    StaffingVacancyResponse(
                        role_id=role.id, role_title=role.title,
                        quantity=role.quantity - assigned,
                    )
                    for role in roles_by_id.values()
                    if (assigned := sum(m.role_id == role.id for m in members)) < role.quantity
                ],
            )
        )
    return output


@router.get("/{opportunity_id}/gaps", response_model=list[CapabilityGapResponse])
async def gaps(
    opportunity_id: uuid.UUID,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> list[CapabilityGap]:
    return await service(session, membership, user).gaps(opportunity_id)
