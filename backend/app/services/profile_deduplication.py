import uuid
from collections import defaultdict
from typing import TypeVar

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.capability import PersonCertification, PersonEducation, PersonSkill
from app.models.document import PersonDocument
from app.models.enums import ProfileStatus
from app.models.experience import EmploymentExperience, ProjectExperience
from app.models.person import Person
from app.models.profile_ai import EvidenceLink, ProfileSuggestion

ProfileRecord = (
    PersonSkill | PersonEducation | PersonCertification | EmploymentExperience | ProjectExperience
)
Record = TypeVar(
    "Record", PersonSkill, PersonEducation, PersonCertification,
    EmploymentExperience, ProjectExperience,
)
RECORDS = {
    "skill": PersonSkill,
    "education": PersonEducation,
    "certification": PersonCertification,
    "employment": EmploymentExperience,
    "project": ProjectExperience,
}
IGNORED = {"id", "organization_id", "person_id", "created_at", "updated_at"}


async def exact_record(
    session: AsyncSession, model: type[Record], org: uuid.UUID,
    person: uuid.UUID, values: dict[str, object],
) -> Record | None:
    # Serialize duplicate checks for concurrent imports of the same person's CV.
    await session.scalar(select(Person.id).where(
        Person.organization_id == org, Person.id == person,
    ).with_for_update())
    query = select(model).where(model.organization_id == org, model.person_id == person)
    for field, value in values.items():
        query = query.where(getattr(model, field) == value)
    return await session.scalar(query.order_by(model.created_at, model.id).limit(1))


def record_key(record: object, fields: list[str]) -> tuple[object, ...]:
    # Preserve every recorded fact, including case, dates, notes and missing values.
    return tuple(getattr(record, name) for name in fields)


async def deduplicate_profiles(
    session: AsyncSession, org: uuid.UUID, *, apply: bool,
) -> dict[str, int]:
    people_query = select(Person.id).where(
        Person.organization_id == org, Person.profile_status != ProfileStatus.ARCHIVED,
    ).order_by(Person.id)
    if apply:
        people_query = people_query.with_for_update()
    person_ids = list(await session.scalars(people_query))
    report: dict[str, int] = {}
    for category, model in RECORDS.items():
        fields = sorted(c.name for c in model.__table__.columns if c.name not in IGNORED)
        query = select(model).where(
            model.organization_id == org, model.person_id.in_(person_ids),
        ).order_by(model.created_at, model.id)
        if apply:
            query = query.with_for_update()
        rows = list(await session.scalars(query))
        groups: dict[tuple[object, ...], list[ProfileRecord]] = defaultdict(list)
        for row in rows:
            groups[(row.person_id, *record_key(row, fields))].append(row)
        count = 0
        for group in groups.values():
            if len(group) < 2:
                continue
            count += len(group) - 1
            if not apply:
                continue
            keep, *duplicates = group
            ids = [row.id for row in duplicates]
            # Repoint acceptance history and retain one link per source document.
            links = list(await session.scalars(select(EvidenceLink).where(
                EvidenceLink.organization_id == org,
                EvidenceLink.person_id == keep.person_id,
                EvidenceLink.entity_type == category,
                EvidenceLink.entity_id.in_([keep.id, *ids]),
            ).order_by(EvidenceLink.created_at, EvidenceLink.id)))
            existing = {link.document_id for link in links if link.entity_id == keep.id}
            for link in links:
                if link.entity_id == keep.id:
                    continue
                if link.document_id in existing:
                    await session.delete(link)
                else:
                    link.entity_id = keep.id
                    existing.add(link.document_id)
            await session.execute(update(ProfileSuggestion).where(
                ProfileSuggestion.organization_id == org,
                ProfileSuggestion.person_id == keep.person_id,
                ProfileSuggestion.category == category,
                ProfileSuggestion.applied_entity_id.in_(ids),
            ).values(applied_entity_id=keep.id))
            if category in {"education", "certification"}:
                column = (
                    PersonDocument.education_id if category == "education"
                    else PersonDocument.certification_id
                )
                await session.execute(update(PersonDocument).where(
                    PersonDocument.organization_id == org,
                    PersonDocument.person_id == keep.person_id, column.in_(ids),
                ).values({column.key: keep.id}))
            await session.flush()
            for row in duplicates:
                await session.delete(row)
        report[category] = count
    if apply:
        await session.commit()
    return report
