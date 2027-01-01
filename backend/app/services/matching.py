import re
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.partial_dates import partial_date_is_expired
from app.models.capability import PersonCertification, PersonEducation, PersonSkill
from app.models.document import PersonDocument
from app.models.enums import ProfileStatus
from app.models.experience import EmploymentExperience, ProjectExperience
from app.models.opportunity_enums import MatchStatus, RequirementImportance, RequirementType
from app.models.person import Person
from app.services.evidence_reasoning import (
    component_groups,
    documentary_proof_subject,
    duration_is_strict,
    positive_clause,
    record_strength,
    scoped_experience_targets,
)
from app.services.matching_semantics import (
    TextEvidence,
    best_strength,
    has_leadership_signal,
    normalize_text,
    requirement_needs_leadership,
    role_relevance,
    semantic_strength,
    unique_duration_months,
)


class RequirementLike(Protocol):
    id: uuid.UUID
    requirement_type: RequirementType
    importance: RequirementImportance
    label: str
    normalized_value: str | None
    values_json: list[str] | None
    minimum_years: float | None
    minimum_count: int | None
    minimum_degree_level: str | None
    operator: str
    weight: float
    evidence_required: bool


DEGREE_RANK: dict[str, int] = {
    "secondary": 1,
    "certificate": 2,
    "diploma": 3,
    "associate": 4,
    "bachelor": 5,
    "master": 6,
    "doctorate": 7,
    "professional": 7,
    "other": 0,
}


@dataclass(frozen=True)
class Evidence:
    source: str
    label: str
    detail: str | None = None

    def as_json(self) -> dict[str, object]:
        return {"source": self.source, "label": self.label, "detail": self.detail}


@dataclass(frozen=True)
class RequirementEvaluation:
    status: MatchStatus
    score: float
    evidence: list[Evidence]
    explanation: str
    relevant_unverified_evidence: bool = False


@dataclass(frozen=True)
class CandidateEvaluation:
    person: Person
    score: float
    mandatory_pass_rate: float
    preferred_pass_rate: float
    mandatory_failed: bool
    mandatory_unverified: bool
    requirement_results: dict[uuid.UUID, RequirementEvaluation]
    role_relevance_score: float = 0.0
    comparable_assignment_count: int = 0
    supporting_requirement_count: int | None = None
    domain_evidence_required: bool = False
    domain_evidence_count: int | None = None


@dataclass
class PersonProfile:
    person: Person
    skills: list[PersonSkill]
    education: list[PersonEducation]
    certifications: list[PersonCertification]
    employment: list[EmploymentExperience]
    projects: list[ProjectExperience]
    documents: list[PersonDocument]


_DOMAIN_TYPES = {
    RequirementType.SKILL, RequirementType.EXPERIENCE, RequirementType.PROJECT_EXPERIENCE,
    RequirementType.SECTOR, RequirementType.CLIENT_EXPERIENCE,
}
_GENERIC_DOMAIN = {
    "team", "leader", "lead", "consultant", "manager", "management",
    "professional", "general", "work", "working", "project", "projects", "experience",
    "years", "year", "minimum", "required", "relevant", "senior", "expert", "specialist",
    "and", "the", "for", "with", "any", "related", "field", "fields",
}


def requires_domain_evidence(requirement: RequirementLike) -> bool:
    if (
        requirement.importance != RequirementImportance.MANDATORY
        or requirement.requirement_type not in _DOMAIN_TYPES
    ):
        return False
    targets = [requirement.normalized_value or "", *(requirement.values_json or [])]
    if requirement.requirement_type == RequirementType.SKILL and not any(targets):
        targets = [requirement.label]
    words = set(re.findall(r"\b[a-z]{3,}\b", normalize(" ".join(targets))))
    return bool(words - _GENERIC_DOMAIN)


def normalize(value: str | None) -> str:
    return normalize_text(value)


def match_strength(haystack: str | None, needle: str | None) -> float:
    return semantic_strength(haystack, needle)


def contains(haystack: str | None, needle: str | None) -> bool:
    return match_strength(haystack, needle) >= 0.75


class MatchingEngine:
    def __init__(self, session: AsyncSession, organization_id: uuid.UUID) -> None:
        self.session = session
        self.organization_id = organization_id

    async def load_profiles(
        self, person_ids: Sequence[uuid.UUID] | None = None,
    ) -> list[PersonProfile]:
        query = select(Person).where(
            Person.organization_id == self.organization_id,
            Person.profile_status != ProfileStatus.ARCHIVED,
        )
        if person_ids is not None:
            query = query.where(Person.id.in_(person_ids))
        people = list(await self.session.scalars(query.order_by(Person.id)))
        if not people:
            return []
        person_ids = [person.id for person in people]
        skills = list(
            await self.session.scalars(
                select(PersonSkill).where(
                    PersonSkill.person_id.in_(person_ids),
                    PersonSkill.organization_id == self.organization_id,
                )
            )
        )
        education = list(
            await self.session.scalars(
                select(PersonEducation).where(
                    PersonEducation.person_id.in_(person_ids),
                    PersonEducation.organization_id == self.organization_id,
                )
            )
        )
        certifications = list(
            await self.session.scalars(
                select(PersonCertification).where(
                    PersonCertification.person_id.in_(person_ids),
                    PersonCertification.organization_id == self.organization_id,
                )
            )
        )
        employment = list(
            await self.session.scalars(
                select(EmploymentExperience).where(
                    EmploymentExperience.person_id.in_(person_ids),
                    EmploymentExperience.organization_id == self.organization_id,
                )
            )
        )
        projects = list(
            await self.session.scalars(
                select(ProjectExperience).where(
                    ProjectExperience.person_id.in_(person_ids),
                    ProjectExperience.organization_id == self.organization_id,
                )
            )
        )
        documents = list(
            await self.session.scalars(
                select(PersonDocument).where(
                    PersonDocument.person_id.in_(person_ids),
                    PersonDocument.organization_id == self.organization_id,
                )
            )
        )
        skill_map: dict[uuid.UUID, list[PersonSkill]] = defaultdict(list)
        education_map: dict[uuid.UUID, list[PersonEducation]] = defaultdict(list)
        cert_map: dict[uuid.UUID, list[PersonCertification]] = defaultdict(list)
        job_map: dict[uuid.UUID, list[EmploymentExperience]] = defaultdict(list)
        project_map: dict[uuid.UUID, list[ProjectExperience]] = defaultdict(list)
        doc_map: dict[uuid.UUID, list[PersonDocument]] = defaultdict(list)
        for skill in skills:
            skill_map[skill.person_id].append(skill)
        for degree in education:
            education_map[degree.person_id].append(degree)
        for cert in certifications:
            cert_map[cert.person_id].append(cert)
        for job in employment:
            job_map[job.person_id].append(job)
        for project in projects:
            project_map[project.person_id].append(project)
        for document in documents:
            doc_map[document.person_id].append(document)
        return [
            PersonProfile(
                person=person,
                skills=skill_map[person.id],
                education=education_map[person.id],
                certifications=cert_map[person.id],
                employment=job_map[person.id],
                projects=project_map[person.id],
                documents=doc_map[person.id],
            )
            for person in people
        ]

    def evaluate_batch(
        self,
        profiles: Sequence[PersonProfile],
        requirements: Sequence[RequirementLike],
        role_title: str | None = None,
        proof_groups: dict[uuid.UUID, uuid.UUID] | None = None,
    ) -> list[CandidateEvaluation]:
        return [
            self.evaluate(profile, requirements, role_title, proof_groups) for profile in profiles
        ]

    def evaluate(
        self,
        profile: PersonProfile,
        requirements: Sequence[RequirementLike],
        role_title: str | None = None,
        proof_groups: dict[uuid.UUID, uuid.UUID] | None = None,
    ) -> CandidateEvaluation:
        results = {req.id: self.evaluate_requirement(profile, req) for req in requirements}
        weighted_total = 0.0
        weighted_score = 0.0
        mandatory_total = 0
        mandatory_credit = 0.0
        preferred_total = 0
        preferred_credit = 0.0
        mandatory_failed = False
        mandatory_unverified = False

        # Group one source-anchored qualification and its required proof for
        # weighting only. Every mandatory condition still has its own hard gate.
        scoring: dict[uuid.UUID, list[RequirementLike]] = defaultdict(list)
        for req in requirements:
            if req.importance != RequirementImportance.INFORMATIONAL:
                scoring[(proof_groups or {}).get(req.id, req.id)].append(req)

        for group in scoring.values():
            importance = group[0].importance
            importance_multiplier = (
                1.35 if importance == RequirementImportance.MANDATORY else 1.0
            )
            weight = max(max(req.weight, 0.01) for req in group) * importance_multiplier
            group_results = [results[req.id] for req in group]
            score = min(result.score for result in group_results)
            weighted_total += weight
            weighted_score += weight * score

            if importance == RequirementImportance.MANDATORY:
                mandatory_total += 1
                credits = []
                for result in group_results:
                    if result.status == MatchStatus.MATCHED:
                        credits.append(1.0)
                    elif result.status == MatchStatus.PARTIAL:
                        credits.append(min(result.score, 0.85))
                        mandatory_failed = True
                    elif result.status == MatchStatus.UNVERIFIED:
                        credits.append(min(result.score, 0.7))
                        mandatory_unverified = True
                    else:
                        credits.append(0.0)
                        mandatory_failed = True
                mandatory_credit += min(credits)
            elif importance == RequirementImportance.PREFERRED:
                preferred_total += 1
                preferred_credit += score

        base_score = 100.0 * (weighted_score / weighted_total) if weighted_total else 0.0
        mandatory_rate = mandatory_credit / mandatory_total if mandatory_total else 1.0
        preferred_rate = preferred_credit / preferred_total if preferred_total else 1.0

        # Make the displayed percentage meaningful: strong evidence across all requirements
        # raises it, while confirmed mandatory gaps reduce it proportionally rather than using
        # an arbitrary fixed 79% ceiling. This still lets genuinely close candidates rank well.
        if mandatory_total:
            qualification_factor = 0.55 + (0.45 * mandatory_rate)
            raw_score = base_score * qualification_factor if mandatory_failed else base_score
        else:
            raw_score = base_score

        # Role relevance is bounded and evidence-backed. It differentiates genuinely close
        # candidates without allowing a job title to substitute for mandatory qualifications.
        relevance = 0.0
        if role_title:
            relevance = role_relevance(
                role_title,
                professional_title=profile.person.professional_title,
                summary=profile.person.summary,
                employment_titles=(item.job_title for item in profile.employment),
                project_roles=(item.role for item in profile.projects),
                education_fields=(
                    item.field_of_study or item.degree_name or "" for item in profile.education
                ),
                skill_names=(item.name for item in profile.skills),
            )
            raw_score = (raw_score * 0.88) + (relevance * 100.0 * 0.12)

        # Tie-breaking credit comes from actual comparable assignment evidence,
        # not the consultant's title, client prestige, or the number of CV entries.
        comparable = {
            normalize(item.label)
            for req in requirements
            if req.importance != RequirementImportance.INFORMATIONAL
            and req.requirement_type in _DOMAIN_TYPES
            and (req.normalized_value or req.values_json)
            for item in results[req.id].evidence
            if item.source == "project"
            and (
                results[req.id].status == MatchStatus.MATCHED
                or results[req.id].relevant_unverified_evidence
            )
        }
        return CandidateEvaluation(
            person=profile.person,
            score=round(max(0.0, min(raw_score, 100.0)), 2),
            mandatory_pass_rate=round(mandatory_rate, 4),
            preferred_pass_rate=round(preferred_rate, 4),
            mandatory_failed=mandatory_failed,
            mandatory_unverified=mandatory_unverified,
            requirement_results=results,
            role_relevance_score=round(relevance, 4),
            comparable_assignment_count=len(comparable),
            domain_evidence_required=any(requires_domain_evidence(req) for req in requirements),
            domain_evidence_count=sum(
                requires_domain_evidence(req)
                and bool(results[req.id].evidence)
                and (
                    results[req.id].status in {MatchStatus.MATCHED, MatchStatus.PARTIAL}
                    or results[req.id].relevant_unverified_evidence
                )
                for req in requirements
            ),
            supporting_requirement_count=sum(
                req.importance != RequirementImportance.INFORMATIONAL
                and bool(results[req.id].evidence)
                and (
                    results[req.id].status in {MatchStatus.MATCHED, MatchStatus.PARTIAL}
                    or results[req.id].relevant_unverified_evidence
                )
                for req in requirements
            ),
        )

    def evaluate_requirement(
        self, profile: PersonProfile, req: RequirementLike
    ) -> RequirementEvaluation:
        dispatch = {
            RequirementType.SKILL: self._skill,
            RequirementType.EDUCATION: self._education,
            RequirementType.CERTIFICATION: self._certification,
            RequirementType.DOCUMENT: self._document,
            RequirementType.EXPERIENCE: self._experience,
            RequirementType.PROJECT_EXPERIENCE: self._project_experience,
            RequirementType.SECTOR: self._sector,
            RequirementType.GEOGRAPHY: self._geography,
            RequirementType.CLIENT_EXPERIENCE: self._client,
            RequirementType.AVAILABILITY: self._availability,
        }
        evaluator = dispatch.get(req.requirement_type)
        if evaluator is None:
            return RequirementEvaluation(
                MatchStatus.UNVERIFIED,
                0.5,
                [],
                "This requirement needs semantic or human verification.",
            )
        return evaluator(profile, req)

    def _targets(self, req: RequirementLike) -> list[str]:
        values = req.values_json or []
        if req.normalized_value:
            values = [req.normalized_value, *values]
        return [value for value in values if value]

    def _skill(self, profile: PersonProfile, req: RequirementLike) -> RequirementEvaluation:
        targets = self._targets(req)
        operator = normalize(req.operator or "match").replace(" ", "_")
        groups = component_groups(
            req.label, targets, operator, getattr(req, "source_excerpt", None),
        )
        evidence: list[Evidence] = []
        confirmed: list[str] = []
        possible: list[str] = []
        missing: list[str] = []
        short_duration = False
        for alternatives in groups:
            title = " or ".join(alternatives)
            best_score = 0.0
            best_evidence: Evidence | None = None
            verified = False
            for target in alternatives:
                for skill in profile.skills:
                    strength, snippet = positive_clause(skill.name, target)
                    if strength < 0.88 or not snippet:
                        continue
                    enough_years = (
                        not req.minimum_years
                        or (skill.years_experience or 0) >= req.minimum_years
                    )
                    if enough_years and not req.evidence_required:
                        verified = True
                    elif not enough_years and skill.years_experience is not None:
                        short_duration = True
                    score = 1.0 if enough_years else 0.70
                    if score > best_score:
                        best_score = score
                        best_evidence = Evidence(
                            "skill", skill.name,
                            f"{skill.years_experience:g} years"
                            if skill.years_experience is not None else None,
                        )
                # Role responsibilities are attributable to the person.
                # Descriptions and project titles alone are contextual.
                for project in profile.projects:
                    fields = (
                        (project.responsibilities, False),
                        (project.description, True),
                        (project.outcomes, True),
                        (project.skills_summary, False),
                        # A comparable assignment title is meaningful context,
                        # but never proves personal proficiency on its own.
                        (project.project_name, False),
                    )
                    for value, action in fields:
                        strength, snippet = positive_clause(
                            value, target, require_action=action,
                        )
                        if strength < 0.75 or not snippet:
                            continue
                        attributable = strength >= 0.88 and value == project.responsibilities
                        if attributable and not req.minimum_years and not req.evidence_required:
                            verified = True
                        score = 0.95 if attributable else 0.75
                        if score > best_score:
                            best_score = score
                            best_evidence = Evidence(
                                "project", project.project_name,
                                f"{project.role}: {snippet}",
                            )
                for job in profile.employment:
                    strength, snippet = positive_clause(job.responsibilities, target)
                    if strength >= 0.88 and snippet:
                        if not req.minimum_years and not req.evidence_required:
                            verified = True
                        if 0.95 > best_score:
                            best_score = 0.95
                            best_evidence = Evidence(
                                "employment", job.job_title,
                                f"{job.employer_name}: {snippet}",
                            )
            if best_evidence:
                evidence.append(best_evidence)
            if verified:
                confirmed.append(title)
            elif best_evidence:
                possible.append(title)
            else:
                missing.append(title)

        total = len(groups)
        if total and len(confirmed) == total:
            return RequirementEvaluation(
                MatchStatus.MATCHED, 1.0, evidence,
                "All required skill components are supported by recorded personal duties "
                "or structured skill evidence.",
            )
        explanations = []
        if confirmed:
            explanations.append("Supported: " + "; ".join(confirmed))
        if possible:
            explanations.append("Verify proficiency, duration or documentation: " + "; ".join(
                possible
            ))
        if missing:
            explanations.append("Not established in available records: " + "; ".join(missing))
        if short_duration:
            explanations.append("Some recorded skill durations are below the threshold.")
        score = (len(confirmed) + 0.6 * len(possible)) / max(1, total)
        return RequirementEvaluation(
            MatchStatus.UNVERIFIED,
            min(0.85, score),
            evidence,
            ". ".join(explanations) + ".",
            relevant_unverified_evidence=bool(evidence),
        )

    def _education(self, profile: PersonProfile, req: RequirementLike) -> RequirementEvaluation:
        min_rank = DEGREE_RANK.get(normalize(req.minimum_degree_level), 0)
        targets = self._targets(req)

        level_eligible = [
            item
            for item in profile.education
            if DEGREE_RANK.get(item.degree_level.value, 0) >= min_rank
        ]
        if not level_eligible:
            return RequirementEvaluation(
                MatchStatus.MISSING if profile.education else MatchStatus.UNVERIFIED,
                0.0,
                [
                    Evidence("education", item.degree_name or item.degree_level.value,
                             item.field_of_study)
                    for item in profile.education[:3]
                ],
                "No recorded degree meets the required level."
                if profile.education else "No education evidence recorded; verify the CV.",
            )

        if not targets:
            field_matches = [(item, 1.0) for item in level_eligible]
            near_matches: list[tuple[PersonEducation, float]] = []
        else:
            field_matches = []
            near_matches = []
            for item in level_eligible:
                strength = max(
                    (
                        max(
                            match_strength(item.field_of_study, target),
                            match_strength(item.degree_name, target),
                        )
                        for target in targets
                    ),
                    default=0.0,
                )
                if strength >= 0.75:
                    field_matches.append((item, strength))
                elif strength >= 0.45:
                    near_matches.append((item, strength))

        if field_matches:
            # A higher or earlier degree must not hide a qualifying documented one.
            documented = {getattr(doc, "education_id", None) for doc in profile.documents}
            item, strength = max(
                field_matches,
                key=lambda pair: (
                    pair[1] >= 0.88 and (not req.evidence_required or pair[0].id in documented),
                    pair[1],
                    DEGREE_RANK.get(pair[0].degree_level.value, 0),
                ),
            )
            linked_documents = [doc for doc in profile.documents if doc.education_id == item.id]
            evidence = [
                Evidence(
                    "education",
                    item.degree_name or item.degree_level.value,
                    item.field_of_study or item.institution,
                )
            ]
            evidence.extend(
                Evidence("document", doc.title, doc.original_filename)
                for doc in linked_documents[:3]
            )
            if req.evidence_required and not linked_documents:
                return RequirementEvaluation(
                    MatchStatus.UNVERIFIED,
                    min(0.78, strength),
                    evidence,
                    (
                        "Degree level and field match, but required documentary "
                        "evidence is not linked."
                    ),
                    relevant_unverified_evidence=True,
                )
            if strength >= 0.88:
                return RequirementEvaluation(
                    MatchStatus.MATCHED,
                    min(1.0, 0.92 + (strength - 0.88)),
                    evidence,
                    "Education level and discipline closely satisfy the requirement.",
                )
            return RequirementEvaluation(
                MatchStatus.PARTIAL,
                strength,
                evidence,
                "Education is related, but the discipline is not a confirmed equivalent.",
            )

        # A source phrase such as "or related field" permits a nearby discipline to be
        # considered, but not to be promoted to a confirmed exact match. This is the guard
        # that keeps plain Economics below Agricultural Economics while still surfacing it
        # for human verification when the TOR explicitly allows related disciplines.
        allows_related = any(
            marker in normalize(req.label)
            for marker in (
                "related field",
                "related discipline",
                "relevant field",
                "equivalent field",
            )
        )
        if allows_related and near_matches:
            item, strength = max(
                near_matches,
                key=lambda pair: (
                    pair[1],
                    DEGREE_RANK.get(pair[0].degree_level.value, 0),
                ),
            )
            return RequirementEvaluation(
                MatchStatus.UNVERIFIED,
                min(0.68, strength),
                [
                    Evidence(
                        "education",
                        item.degree_name or item.degree_level.value,
                        item.field_of_study or item.institution,
                    )
                ],
                (
                    "The degree level is sufficient and the discipline may be related, "
                    "but equivalence to the requested field needs verification."
                ),
                relevant_unverified_evidence=True,
            )

        item = max(
            level_eligible,
            key=lambda degree: DEGREE_RANK.get(degree.degree_level.value, 0),
        )
        evidence = [
            Evidence(
                "education",
                item.degree_name or item.degree_level.value,
                item.field_of_study,
            )
        ]
        return RequirementEvaluation(
            MatchStatus.MISSING
            if req.importance == RequirementImportance.MANDATORY
            else MatchStatus.UNVERIFIED,
            0.15 if req.importance == RequirementImportance.MANDATORY else 0.3,
            evidence,
            (
                "Required degree level is present, but the requested discipline is "
                "not supported by the education record."
            ),
        )

    def _certification(self, profile: PersonProfile, req: RequirementLike) -> RequirementEvaluation:
        targets = self._targets(req)
        scored = [
            (item, max((match_strength(item.name, target) for target in targets), default=0.0))
            for item in profile.certifications
        ]
        matches = [(item, strength) for item, strength in scored if strength >= 0.75]
        if not matches:
            if profile.certifications:
                return RequirementEvaluation(
                    MatchStatus.MISSING
                    if req.importance == RequirementImportance.MANDATORY
                    else MatchStatus.UNVERIFIED,
                    0.15 if req.importance == RequirementImportance.MANDATORY else 0.3,
                    [
                        Evidence("certification", item.name, item.issuer)
                        for item in profile.certifications[:5]
                    ],
                    "Certification records exist, but none supports the requested credential.",
                )
            return RequirementEvaluation(
                MatchStatus.UNVERIFIED,
                0.0,
                [],
                "No certification evidence recorded; verify supporting credentials.",
            )
        documented = {getattr(doc, "certification_id", None) for doc in profile.documents}

        def credential_priority(
            pair: tuple[PersonCertification, float],
        ) -> tuple[bool, bool, float]:
            credential, score = pair
            current = not credential.expiry_date or not partial_date_is_expired(
                credential.expiry_date
            )
            supported = not req.evidence_required or credential.id in documented
            return current and supported and score >= 0.88, current, score

        item, strength = max(matches, key=credential_priority)
        linked_documents = [doc for doc in profile.documents if doc.certification_id == item.id]
        if item.expiry_date and partial_date_is_expired(item.expiry_date):
            return RequirementEvaluation(
                MatchStatus.PARTIAL,
                0.4,
                [Evidence("certification", item.name, f"expired {item.expiry_date}")],
                "Certification matches but appears expired.",
            )
        if req.evidence_required and not linked_documents:
            return RequirementEvaluation(
                MatchStatus.UNVERIFIED,
                min(0.78, strength),
                [Evidence("certification", item.name, item.issuer)],
                "Certification matches, but required documentary evidence is not linked.",
                relevant_unverified_evidence=True,
            )
        evidence = [Evidence("certification", item.name, item.issuer)]
        evidence.extend(
            Evidence("document", doc.title, doc.original_filename) for doc in linked_documents[:3]
        )
        return RequirementEvaluation(
            MatchStatus.MATCHED if strength >= 0.88 else MatchStatus.PARTIAL,
            min(1.0, strength + 0.05),
            evidence,
            "Certification evidence closely matches the requested credential.",
        )

    def _document(self, profile: PersonProfile, req: RequirementLike) -> RequirementEvaluation:
        targets = self._targets(req)
        minimum = req.minimum_count or 1
        proof_subject = documentary_proof_subject(getattr(req, "source_excerpt", None))

        certificate_required = bool(re.search(
            r"\b(?:certificate|certificates|reference letters?|proof of completion)\b",
            req.label, re.I,
        ))

        def document_strength(document: PersonDocument) -> float:
            kind = getattr(document, "document_type", None)
            kind = getattr(kind, "value", kind)
            # A CV, degree or unrelated PDF cannot count as a service certificate.
            allowed_kinds = {"good_completion_certificate", "certificate"}
            if re.search(r"\breferences?|reference letters?\b", req.label, re.I):
                allowed_kinds.add("reference_letter")
            if certificate_required and kind is not None and kind not in allowed_kinds:
                return 0.0
            title_text = " ".join(
                filter(None, (document.title, document.original_filename))
            )
            if certificate_required and kind in {None, "certificate"} and not re.search(
                r"\b(?:completion|rendered services|services rendered|reference|assignment)\b",
                title_text, re.I,
            ):
                return 0.0
            texts = (document.title, document.description, document.original_filename)
            # A certificate from an unrelated assignment cannot prove the
            # experience identified in the source, even when the extracted
            # certificate label is generic.
            if proof_subject and record_strength(texts, proof_subject) < 0.88:
                return 0.0
            if not targets:
                return 1.0
            return max(
                (record_strength(texts, target) for target in targets),
                default=0.0,
            )

        scored_documents = [
            (document, document_strength(document)) for document in profile.documents
        ]
        matched_documents = [
            (document, strength) for document, strength in scored_documents if strength >= 0.75
        ]
        matched_documents.sort(key=lambda pair: pair[1], reverse=True)
        unique_documents: dict[str, tuple[PersonDocument, float]] = {}
        for item, strength in matched_documents:
            key = normalize(item.title) + "|" + normalize(item.original_filename)
            unique_documents.setdefault(key, (item, strength))
        matched_documents = list(unique_documents.values())

        if len(matched_documents) >= minimum:
            evidence = [
                Evidence("document", item.title, item.original_filename)
                for item, _ in matched_documents[: max(5, minimum)]
            ]
            return RequirementEvaluation(
                MatchStatus.MATCHED,
                1.0,
                evidence,
                f"Found {len(matched_documents)} matching documents vs {minimum} required.",
            )

        project_evidence: list[Evidence] = []
        for project in profile.projects:
            texts = (
                project.role,
                project.project_name,
                project.sector,
                project.description,
                project.responsibilities,
                project.outcomes,
                project.skills_summary,
            )
            strength = (
                max((best_strength(texts, target) for target in targets), default=0.0)
                if targets
                else (record_strength(texts, proof_subject) if proof_subject else 0.0)
            )
            if proof_subject and record_strength(texts, proof_subject) < 0.75:
                continue
            if strength >= 0.75:
                project_evidence.append(Evidence("project", project.project_name, project.role))

        evidence = [
            Evidence("document", item.title, item.original_filename)
            for item, _ in matched_documents[:5]
        ]
        evidence.extend(project_evidence[:5])

        if matched_documents or project_evidence:
            return RequirementEvaluation(
                MatchStatus.UNVERIFIED,
                0.65 if project_evidence else 0.55,
                evidence,
                (
                    f"Only {len(matched_documents)} of {minimum} required matching documents "
                    "are linked. Relevant assignment history exists, but the documentary "
                    "evidence must be verified."
                ),
                relevant_unverified_evidence=True,
            )

        # An absent upload is not proof that the consultant lacks the requested certificate or
        # reference. Treat it as an evidence-verification issue rather than a confirmed
        # qualification failure.
        return RequirementEvaluation(
            MatchStatus.UNVERIFIED,
            0.4,
            [
                Evidence("document", item.title, item.original_filename)
                for item in profile.documents[:3]
            ],
            (
                f"No matching documentary evidence is linked for the {minimum} required "
                "item(s). Verify the consultant's supporting documents before concluding "
                "that the requirement is not met."
            ),
        )

    def _experience(self, profile: PersonProfile, req: RequirementLike) -> RequirementEvaluation:
        targets = self._targets(req)
        operator = normalize(req.operator or "match").replace(" ", "_")
        strict = duration_is_strict(
            req.label, getattr(req, "source_excerpt", None), req.minimum_years or 0.0,
        )

        def duration_met(years: float, minimum: float) -> bool:
            return years > minimum if strict else years >= minimum

        evidence_records: list[TextEvidence] = []
        for employment_item in profile.employment:
            evidence_records.append(
                TextEvidence(
                    source="employment",
                    label=employment_item.job_title,
                    detail=employment_item.employer_name,
                    texts=(
                        employment_item.job_title,
                        employment_item.industry,
                        employment_item.description,
                        employment_item.responsibilities,
                        employment_item.achievements,
                    ),
                    start_date=employment_item.start_date,
                    end_date=employment_item.end_date or (
                        date.today().isoformat() if getattr(employment_item, "is_current", False)
                        else None
                    ),
                )
            )
        for project_item in profile.projects:
            evidence_records.append(
                TextEvidence(
                    source="project",
                    label=project_item.project_name,
                    detail=project_item.role,
                    texts=(
                        project_item.role,
                        project_item.project_name,
                        project_item.sector,
                        project_item.description,
                        project_item.responsibilities,
                        project_item.outcomes,
                        project_item.skills_summary,
                    ),
                    start_date=project_item.start_date,
                    end_date=project_item.end_date or (
                        date.today().isoformat() if getattr(project_item, "is_current", False)
                        else None
                    ),
                )
            )

        if not targets:
            months = unique_duration_months(
                (record.start_date, record.end_date) for record in evidence_records
                if record.start_date and record.end_date
            )
            years = months / 12
            minimum = req.minimum_years or 0.0
            if evidence_records and (not minimum or duration_met(years, minimum)):
                return RequirementEvaluation(
                    MatchStatus.UNVERIFIED if req.evidence_required else MatchStatus.MATCHED,
                    1.0,
                    [
                        Evidence(record.source, record.label, record.detail)
                        for record in evidence_records[:5]
                    ],
                    f"Recorded professional history is {years:.1f} non-overlapping years.",
                )
            score = min(0.85, years / minimum) if minimum else 0.0
            unknown_dates = any(
                not record.start_date or not record.end_date for record in evidence_records
            )
            return RequirementEvaluation(
                MatchStatus.UNVERIFIED if unknown_dates or not years else MatchStatus.PARTIAL,
                score,
                [
                    Evidence(record.source, record.label, record.detail)
                    for record in evidence_records[:5]
                ],
                f"Recorded professional history is {years:.1f} years vs {minimum:g} required.",
            )

        duration_scope = scoped_experience_targets(
            req.label, getattr(req, "source_excerpt", None),
        )
        if duration_scope:
            targets = list(duration_scope)
            operator = "all_of"
        strengths_by_target: dict[str, list[tuple[TextEvidence, float]]] = {}
        leadership_required = requirement_needs_leadership(req.label)
        for target in targets:
            scored = [
                (record, record_strength(record.texts, target))
                for record in evidence_records
                if not leadership_required or has_leadership_signal(record.texts[:2])
            ]
            strengths_by_target[target] = [pair for pair in scored if pair[1] >= 0.75]

        required_targets = targets if operator == "all_of" else []
        missing_targets = [
            target for target in required_targets if not strengths_by_target[target]
        ]
        if missing_targets:
            supported = [
                (target, pair)
                for target in targets
                for pair in strengths_by_target[target][:3]
            ]
            return RequirementEvaluation(
                MatchStatus.UNVERIFIED,
                0.75 * (len(targets) - len(missing_targets)) / max(1, len(targets)),
                [
                    Evidence(record.source, record.label, f"{target}: {record.detail or ''}")
                    for target, (record, _) in supported[:8]
                ],
                "Supported dimensions: " + "; ".join(
                    target for target in targets if target not in missing_targets
                ) + ". Not established: " + "; ".join(missing_targets) + ".",
                relevant_unverified_evidence=bool(supported),
            )

        matched_pairs: list[tuple[TextEvidence, float]] = []
        if operator == "all_of":
            for target in targets:
                matched_pairs.extend(strengths_by_target[target])
        else:
            for target in targets:
                matched_pairs.extend(strengths_by_target[target])
        dedup: dict[tuple[str, str, str | None], tuple[TextEvidence, float]] = {}
        for record, strength in matched_pairs:
            key = (record.source, record.label, record.start_date)
            previous = dedup.get(key)
            if previous is None or strength > previous[1]:
                dedup[key] = (record, strength)
        matches = sorted(dedup.values(), key=lambda pair: pair[1], reverse=True)

        if not matches:
            return RequirementEvaluation(
                MatchStatus.UNVERIFIED,
                0.1,
                [],
                "Recorded history does not establish the requested experience area.",
            )

        leadership_required = requirement_needs_leadership(req.label)
        if leadership_required and not has_leadership_signal(
            text for record, _ in matches for text in record.texts
        ):
            return RequirementEvaluation(
                MatchStatus.PARTIAL,
                0.62,
                [Evidence(record.source, record.label, record.detail) for record, _ in matches[:5]],
                "Relevant experience exists, but leadership of that work is not confirmed.",
            )

        duration_matches = strengths_by_target[targets[0]] if duration_scope else matches
        strong_duration_matches = [
            (record, strength) for record, strength in duration_matches if strength >= 0.88
        ]
        months = unique_duration_months(
            (record.start_date, record.end_date) for record, _ in strong_duration_matches
            if record.start_date and record.end_date
        )
        years = months / 12
        minimum = req.minimum_years or 0.0
        undated = [
            record for record, _ in duration_matches
            if not record.start_date or not record.end_date
        ]
        near_duration = any(strength < 0.88 for _, strength in duration_matches)
        if operator == "all_of" and targets:
            # Combined duration is not proof of the duration of every dimension.
            # Unless the source says "each", ambiguous shared durations need
            # review rather than a false hard rejection or a full pass.
            if minimum and not duration_scope:
                per_target_years = [
                    unique_duration_months(
                        (record.start_date, record.end_date)
                        for record, strength in strengths_by_target[target]
                        if strength >= 0.88 and record.start_date and record.end_date
                    ) / 12
                    for target in targets
                ]
                weakest_years = min(per_target_years)
                source_wording = normalize(
                    req.label + " " + (getattr(req, "source_excerpt", None) or "")
                )
                if duration_met(years, minimum) and not duration_met(weakest_years, minimum):
                    if "each" not in source_wording.split():
                        return RequirementEvaluation(
                            MatchStatus.UNVERIFIED, 0.65,
                            [Evidence(record.source, record.label, record.detail)
                             for record, _ in matches[:5]],
                            "Combined relevant duration meets the threshold, but its "
                            "application to each required dimension needs verification.",
                            relevant_unverified_evidence=True,
                        )
                    years = weakest_years
            target_strengths = [
                max((score for _, score in strengths_by_target[target]), default=0.0)
                for target in targets
            ]
            strength = min(target_strengths)
        else:
            strength = max(score for _, score in matches)
        evidence = [
            Evidence(record.source, record.label, record.detail) for record, _ in matches[:5]
        ]

        if minimum and not duration_met(years, minimum):
            if undated or near_duration:
                return RequirementEvaluation(
                    MatchStatus.UNVERIFIED,
                    min(0.72, max(0.5, years / minimum if minimum else 0.5)),
                    evidence,
                    (
                        f"Verified non-overlapping relevant experience is {years:.1f} years, "
                        "and additional relevant records need date or scope verification."
                    ),
                    relevant_unverified_evidence=True,
                )
            return RequirementEvaluation(
                MatchStatus.PARTIAL,
                min(0.85, years / minimum),
                evidence,
                (
                    f"Relevant non-overlapping experience is {years:.1f} years "
                    f"vs {minimum:g} required."
                ),
            )

        return RequirementEvaluation(
            MatchStatus.MATCHED if strength >= 0.88 and not req.evidence_required
            else MatchStatus.UNVERIFIED,
            min(1.0, strength + 0.05),
            evidence,
            f"Found {years:.1f} non-overlapping years of relevant experience."
            + (" Verify required documentation." if req.evidence_required else ""),
            relevant_unverified_evidence=True,
        )

    def _project_experience(
        self,
        profile: PersonProfile,
        req: RequirementLike,
    ) -> RequirementEvaluation:
        targets = self._targets(req)
        operator = normalize(req.operator or "match").replace(" ", "_")
        records = [
            TextEvidence(
                source="project",
                label=item.project_name,
                detail=item.role,
                texts=(
                    item.project_name,
                    item.role,
                    item.description,
                    item.sector,
                    item.skills_summary,
                    item.responsibilities,
                    item.outcomes,
                    item.client_name,
                ),
                start_date=item.start_date,
                end_date=item.end_date or (
                    date.today().isoformat() if getattr(item, "is_current", False) else None
                ),
            )
            for item in profile.projects
        ]

        # Every counted project must satisfy the required combination itself.
        # Different projects cannot be combined into a fictitious similar assignment.
        pairs: list[tuple[TextEvidence, float]] = []
        partial: list[tuple[TextEvidence, float]] = []
        for record in records:
            if requirement_needs_leadership(req.label) and not has_leadership_signal(
                record.texts[:2]
            ):
                continue
            scores = [record_strength(record.texts, target) for target in targets]
            score = (
                min(scores) if operator == "all_of" else max(scores)
            ) if scores else 1.0
            if score >= 0.75:
                pairs.append((record, score))
            elif scores and max(scores) >= 0.75:
                partial.append((record, max(scores)))
        if not pairs and partial:
            return RequirementEvaluation(
                MatchStatus.UNVERIFIED, 0.55,
                [Evidence(record.source, record.label, record.detail)
                 for record, _ in partial[:5]],
                "Relevant project components exist, but no single assignment confirms "
                "the full required combination.",
                relevant_unverified_evidence=True,
            )

        dedup: dict[str, tuple[TextEvidence, float]] = {}
        for record, strength in pairs:
            # The same assignment can be imported with different date precision.\n            # Repeated titles require distinct proof before increasing project counts.\n            key = normalize(record.label)
            if key not in dedup or strength > dedup[key][1]:
                dedup[key] = (record, strength)
        matches = sorted(dedup.values(), key=lambda pair: pair[1], reverse=True)

        strong_matches = [(record, score) for record, score in matches if score >= 0.88]
        if req.minimum_count and len(strong_matches) < req.minimum_count:
            score = min(0.85, len(strong_matches) / req.minimum_count)
            return RequirementEvaluation(
                MatchStatus.UNVERIFIED,
                score,
                [Evidence(record.source, record.label, record.detail) for record, _ in matches[:5]],
                f"Recorded {len(strong_matches)} strongly comparable projects "
                f"vs {req.minimum_count} required; "
                "additional project evidence needs verification.",
                relevant_unverified_evidence=bool(matches),
            )

        if req.minimum_years:
            months = unique_duration_months(
                (record.start_date, record.end_date) for record, _ in strong_matches
                if record.start_date and record.end_date
            )
            years = months / 12
            undated = [
                record for record, _ in matches if not record.start_date or not record.end_date
            ]
            if years < req.minimum_years and (undated or len(strong_matches) < len(matches)):
                return RequirementEvaluation(
                    MatchStatus.UNVERIFIED,
                    0.55,
                    [
                        Evidence(record.source, record.label, record.detail)
                        for record, _ in matches[:5]
                    ],
                    (
                        f"Verified non-overlapping relevant project duration is {years:.1f} years, "
                        "but some relevant projects need date or scope verification."
                    ),
                    relevant_unverified_evidence=True,
                )
            if years < req.minimum_years:
                score = min(0.85, years / req.minimum_years)
                return RequirementEvaluation(
                    MatchStatus.PARTIAL if matches else MatchStatus.MISSING,
                    score,
                    [
                        Evidence(record.source, record.label, record.detail)
                        for record, _ in matches[:5]
                    ],
                    (
                        f"Relevant project duration is {years:.1f} years "
                        f"vs {req.minimum_years:g} required."
                    ),
                )

        if matches:
            strength = max(score for _, score in matches)
            return RequirementEvaluation(
                MatchStatus.MATCHED if strength >= 0.88 and not req.evidence_required
                else MatchStatus.UNVERIFIED,
                min(1.0, strength + 0.05),
                [Evidence(record.source, record.label, record.detail) for record, _ in matches[:5]],
                "Comparable recorded assignments support the requested domain."
                if not req.evidence_required else "Verify the required assignment documentation.",
                relevant_unverified_evidence=True,
            )

        if profile.projects:
            return RequirementEvaluation(
                MatchStatus.UNVERIFIED,
                0.0,
                [],
                "Recorded projects do not establish the requested project domain.",
            )
        return RequirementEvaluation(
            MatchStatus.UNVERIFIED, 0.0, [], "No project evidence recorded; verify the CV."
        )

    def _sector(self, profile: PersonProfile, req: RequirementLike) -> RequirementEvaluation:
        targets = self._targets(req)
        employment = [
            item
            for item in profile.employment
            if any(contains(item.industry, target) for target in targets)
        ]
        projects = [
            item
            for item in profile.projects
            if any(contains(item.sector, target) for target in targets)
        ]
        evidence = [
            Evidence("employment", item.employer_name, item.industry) for item in employment[:3]
        ] + [Evidence("project", item.project_name, item.sector) for item in projects[:5]]
        if evidence:
            return RequirementEvaluation(
                MatchStatus.MATCHED,
                1.0,
                evidence,
                "Sector evidence was found.",
            )
        if profile.employment or profile.projects:
            return RequirementEvaluation(
                MatchStatus.UNVERIFIED,
                0.5,
                [],
                (
                    "Professional history exists, but the sector wording is not a direct match. "
                    "This requires verification rather than automatic rejection."
                ),
            )
        return RequirementEvaluation(
            MatchStatus.MISSING,
            0.0,
            [],
            "No sector evidence is recorded for this person.",
        )

    def _geography(self, profile: PersonProfile, req: RequirementLike) -> RequirementEvaluation:
        targets = self._targets(req)
        evidence: list[Evidence] = []
        if any(
            contains(profile.person.country_of_residence, target)
            or contains(profile.person.nationality, target)
            for target in targets
        ):
            evidence.append(
                Evidence(
                    "person",
                    profile.person.display_name,
                    profile.person.country_of_residence,
                )
            )
        evidence.extend(
            Evidence("employment", item.employer_name, item.country)
            for item in profile.employment
            if any(contains(item.country, t) or contains(item.location, t) for t in targets)
        )
        evidence.extend(
            Evidence("project", item.project_name, item.country)
            for item in profile.projects
            if any(contains(item.country, t) or contains(item.location, t) for t in targets)
        )
        if evidence:
            return RequirementEvaluation(
                MatchStatus.MATCHED,
                1.0,
                evidence[:6],
                "Geographic experience was found.",
            )
        return RequirementEvaluation(MatchStatus.MISSING, 0.0, [], "No geographic evidence found.")

    def _client(self, profile: PersonProfile, req: RequirementLike) -> RequirementEvaluation:
        targets = self._targets(req)
        projects = [
            item
            for item in profile.projects
            if any(contains(item.client_name, target) for target in targets)
        ]
        if projects:
            return RequirementEvaluation(
                MatchStatus.MATCHED,
                1.0,
                [Evidence("project", item.project_name, item.client_name) for item in projects[:5]],
                "Client experience was found in project records.",
            )
        if profile.projects:
            return RequirementEvaluation(
                MatchStatus.UNVERIFIED,
                0.5,
                [
                    Evidence("project", item.project_name, item.client_name)
                    for item in profile.projects[:5]
                ],
                (
                    "Project/client history exists, but no direct client-name match was found. "
                    "Review equivalent client categories before rejecting."
                ),
            )
        return RequirementEvaluation(
            MatchStatus.MISSING,
            0.0,
            [],
            "No client/project evidence is recorded for this person.",
        )

    def _availability(self, profile: PersonProfile, req: RequirementLike) -> RequirementEvaluation:
        expected = normalize(req.normalized_value or "available")
        actual = normalize(profile.person.availability_status.value)
        if expected in actual or actual == "available":
            return RequirementEvaluation(
                MatchStatus.MATCHED,
                1.0,
                [
                    Evidence(
                        "person",
                        profile.person.display_name,
                        profile.person.availability_status.value,
                    )
                ],
                "Availability status satisfies the requirement.",
            )
        if actual == "partially available":
            return RequirementEvaluation(
                MatchStatus.PARTIAL,
                0.6,
                [
                    Evidence(
                        "person",
                        profile.person.display_name,
                        profile.person.availability_status.value,
                    )
                ],
                "Person is only partially available.",
            )
        return RequirementEvaluation(
            MatchStatus.MISSING,
            0.0,
            [],
            "Person is not recorded as available.",
        )
