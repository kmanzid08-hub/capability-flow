import uuid
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Response, status

from app.api.dependencies import ActiveMembership, CurrentUser, SessionDep
from app.models.enums import MembershipRole
from app.models.person import Person
from app.repositories.people import PersonRepository
from app.schemas.person import PeoplePage, PersonCreate, PersonResponse, PersonUpdate
from app.services.people import PersonService
from app.services.profile_deduplication import deduplicate_profiles

router = APIRouter(prefix="/people", tags=["people"])
WRITE_ROLES = {
    MembershipRole.OWNER,
    MembershipRole.ADMIN,
    MembershipRole.MANAGER,
    MembershipRole.DATA_ENTRY,
}


def require_write_access(membership: ActiveMembership) -> None:
    if membership.role not in WRITE_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Write access is required"
        )


@router.get("/search/experience", response_model=PeoplePage)
@router.get("/search", response_model=PeoplePage)
@router.get("", response_model=PeoplePage)
async def list_people(
    membership: ActiveMembership,
    session: SessionDep,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    education: str = Query(default="", max_length=160),
    experience: str = Query(default="", max_length=160),
    experience_kind: Literal["all", "consulting"] = "all",
    minimum_years: int = Query(default=0, ge=0, le=50),
) -> PeoplePage:
    try:
        repo = PersonRepository(session, membership.organization_id)
        durations = None
        eligible_ids = None
        if experience.strip() or minimum_years or experience_kind == "consulting":
            durations = await repo.experience_days(
                experience, consulting_only=experience_kind == "consulting",
            )
            eligible_ids = [
                person_id for person_id, days in durations.items()
                if days >= minimum_years * 365
            ]
        items, total = await repo.list(
            limit=limit, offset=offset, education=education, experience=experience,
            eligible_ids=eligible_ids,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return PeoplePage(
        items=items, total=total, limit=limit, offset=offset,
        experience_days=(
            {str(person.id): durations.get(person.id, 0) for person in items}
            if durations is not None else None
        ),
    )


@router.post("", response_model=PersonResponse, status_code=status.HTTP_201_CREATED)
async def create_person(
    data: PersonCreate,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> Person:
    require_write_access(membership)
    return await PersonService(session, membership.organization_id, user.id).create(data)


@router.get("/duplicates", response_model=dict[str, int])
async def preview_duplicates(
    membership: ActiveMembership, session: SessionDep,
) -> dict[str, int]:
    if membership.role not in {MembershipRole.OWNER, MembershipRole.ADMIN}:
        raise HTTPException(status_code=403, detail="Workspace administration required")
    return await deduplicate_profiles(session, membership.organization_id, apply=False)


@router.post("/duplicates", response_model=dict[str, int])
async def merge_duplicates(
    membership: ActiveMembership, session: SessionDep,
) -> dict[str, int]:
    if membership.role not in {MembershipRole.OWNER, MembershipRole.ADMIN}:
        raise HTTPException(status_code=403, detail="Workspace administration required")
    return await deduplicate_profiles(session, membership.organization_id, apply=True)


@router.get("/{person_id}", response_model=PersonResponse)
async def get_person(
    person_id: uuid.UUID,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> Person:
    return await PersonService(session, membership.organization_id, user.id).get_or_404(person_id)


@router.patch("/{person_id}", response_model=PersonResponse)
async def update_person(
    person_id: uuid.UUID,
    data: PersonUpdate,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> Person:
    require_write_access(membership)
    return await PersonService(session, membership.organization_id, user.id).update(person_id, data)


@router.delete("/{person_id}", status_code=status.HTTP_204_NO_CONTENT)
async def archive_person(
    person_id: uuid.UUID,
    membership: ActiveMembership,
    user: CurrentUser,
    session: SessionDep,
) -> Response:
    require_write_access(membership)
    await PersonService(session, membership.organization_id, user.id).archive(person_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
