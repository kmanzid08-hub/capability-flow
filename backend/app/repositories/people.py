import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.models.capability import PersonEducation
from app.models.enums import ProfileStatus
from app.models.experience import EmploymentExperience, ProjectExperience
from app.models.person import Person


def search_terms(value: str) -> list[str]:
    terms = dict.fromkeys(s.strip().lower() for s in value.split(",") if s.strip())
    if len(terms) > 8:
        raise ValueError("Use up to eight alternatives in each filter.")
    return list(terms)


class PersonRepository:
    def __init__(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
    ) -> None:
        self.session = session
        self.organization_id = organization_id

    async def list(
        self,
        *,
        limit: int,
        offset: int,
        education: str = "",
        experience: str = "",
    ) -> tuple[list[Person], int]:
        tenant_filter: list[ColumnElement[bool]] = [
            Person.organization_id == self.organization_id,
            Person.profile_status != ProfileStatus.ARCHIVED,
        ]
        degrees = search_terms(education)
        work = search_terms(experience)
        if degrees:
            edu = PersonEducation
            tenant_filter.append(select(edu.id).where(
                edu.organization_id == self.organization_id,
                edu.person_id == Person.id,
                or_(*(
                    func.lower(column).contains(term, autoescape=True)
                    for column in (edu.degree_name, edu.field_of_study)
                    for term in degrees
                )),
            ).exists())
        if work:
            job = EmploymentExperience
            project = ProjectExperience
            jobs = select(job.id).where(
                job.organization_id == self.organization_id,
                job.person_id == Person.id,
                or_(*(
                    func.lower(column).contains(term, autoescape=True)
                    for column in (
                        job.employer_name, job.job_title, job.industry, job.description,
                        job.responsibilities, job.achievements,
                    )
                    for term in work
                )),
            ).exists()
            projects = select(project.id).where(
                project.organization_id == self.organization_id,
                project.person_id == Person.id,
                or_(*(
                    func.lower(column).contains(term, autoescape=True)
                    for column in (
                        project.project_name, project.client_name, project.role, project.sector,
                        project.description, project.responsibilities, project.outcomes,
                        project.skills_summary,
                    )
                    for term in work
                )),
            ).exists()
            tenant_filter.append(or_(jobs, projects))

        rows = await self.session.scalars(
            select(Person)
            .where(*tenant_filter)
            .order_by(Person.display_name, Person.id)
            .limit(limit)
            .offset(offset)
        )

        total = await self.session.scalar(select(func.count(Person.id)).where(*tenant_filter))

        return list(rows), total or 0

    async def get(
        self,
        person_id: uuid.UUID,
        *,
        include_archived: bool = False,
    ) -> Person | None:
        query = select(Person).where(
            Person.id == person_id,
            Person.organization_id == self.organization_id,
        )

        if not include_archived:
            query = query.where(Person.profile_status != ProfileStatus.ARCHIVED)

        result = await self.session.scalars(query)
        return result.first()

    def add(self, person: Person) -> None:
        if person.organization_id != self.organization_id:
            raise ValueError("Person organization does not match repository context")

        self.session.add(person)
