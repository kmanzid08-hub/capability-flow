import uuid
from collections import defaultdict
from datetime import date

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.models.capability import PersonEducation
from app.models.enums import ProfileStatus
from app.models.experience import EmploymentExperience, ProjectExperience
from app.models.person import Person
from app.services.directory_experience import consultancy_role, recorded_period, union_days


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
        eligible_ids: list[uuid.UUID] | None = None,
    ) -> tuple[list[Person], int]:
        tenant_filter: list[ColumnElement[bool]] = [
            Person.organization_id == self.organization_id,
            Person.profile_status != ProfileStatus.ARCHIVED,
        ]
        if eligible_ids is not None:
            tenant_filter.append(Person.id.in_(eligible_ids))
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

    async def experience_days(
        self, experience: str, *, consulting_only: bool = False,
    ) -> dict[uuid.UUID, int]:
        terms = search_terms(experience)
        periods: dict[uuid.UUID, list[tuple[date, date]]] = defaultdict(list)
        today = date.today()
        job = EmploymentExperience
        project = ProjectExperience
        jobs = select(job).where(job.organization_id == self.organization_id)
        projects = select(project).where(project.organization_id == self.organization_id)
        if terms:
            jobs = jobs.where(or_(*(
                func.lower(column).contains(term, autoescape=True)
                for column in (
                    job.employer_name, job.job_title, job.industry, job.description,
                    job.responsibilities, job.achievements,
                )
                for term in terms
            )))
            projects = projects.where(or_(*(
                func.lower(column).contains(term, autoescape=True)
                for column in (
                    project.project_name, project.client_name, project.role, project.sector,
                    project.description, project.responsibilities, project.outcomes,
                    project.skills_summary,
                )
                for term in terms
            )))
        for row in await self.session.scalars(jobs):
            if consulting_only and not consultancy_role(row.job_title, row.employment_type):
                continue
            entries = periods[row.person_id]
            period = recorded_period(row.start_date, row.end_date, row.is_current, today)
            if period:
                entries.append(period)
        for assignment in await self.session.scalars(projects):
            if consulting_only and not consultancy_role(assignment.role):
                continue
            entries = periods[assignment.person_id]
            period = recorded_period(
                assignment.start_date, assignment.end_date, assignment.is_current, today,
            )
            if period:
                entries.append(period)
        return {person_id: union_days(entries) for person_id, entries in periods.items()}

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
