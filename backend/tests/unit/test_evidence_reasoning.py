import uuid
from types import SimpleNamespace

from app.models.opportunity_enums import MatchStatus, RequirementImportance, RequirementType
from app.services.evidence_reasoning import (
    component_groups,
    positive_clause,
    record_strength,
    scoped_experience_targets,
)
from app.services.matching import MatchingEngine, PersonProfile
from app.services.matching_semantics import semantic_strength
from app.services.team_optimizer import staffing_class


def req(kind: RequirementType, label: str, **overrides: object) -> SimpleNamespace:
    fields: dict[str, object] = {
        "id": uuid.uuid4(),
        "requirement_type": kind,
        "importance": RequirementImportance.MANDATORY,
        "label": label,
        "normalized_value": label,
        "values_json": None,
        "minimum_years": None,
        "minimum_count": None,
        "minimum_degree_level": None,
        "operator": "match",
        "weight": 3,
        "evidence_required": False,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def project(title: str, duties: str, **overrides: object) -> SimpleNamespace:
    fields: dict[str, object] = {
        "project_name": title, "role": "Lead Consultant", "sector": None,
        "description": None, "responsibilities": duties, "skills_summary": None,
        "outcomes": None, "client_name": "Example", "start_date": None, "end_date": None,
        "is_current": False,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def profile(*, projects=None, documents=None, employment=None) -> PersonProfile:
    return PersonProfile(
        person=SimpleNamespace(
            id=uuid.uuid4(), professional_title="Consultant", summary=None,
        ),
        skills=[], education=[], certifications=[], projects=projects or [],
        documents=documents or [], employment=employment or [],
    )


def engine() -> MatchingEngine:
    return MatchingEngine(None, uuid.uuid4())  # type: ignore[arg-type]


def test_long_skill_list_uses_personal_project_duties() -> None:
    label = "Capital budgeting, sensitivity and risk analysis, and NPV/IRR calculations"
    groups = component_groups(label, ["Finance"], "match")
    assert len(groups) == 5
    result = engine().evaluate_requirement(
        profile(projects=[
            project("Infrastructure appraisal", (
                "Prepared capital budgeting; performed sensitivity analysis; "
                "conducted risk analysis; calculated NPV; calculated IRR"
            )),
        ]),
        req(RequirementType.SKILL, label, normalized_value="Finance"),
    )
    assert result.status == MatchStatus.MATCHED
    assert any("NPV" in (item.detail or "") for item in result.evidence)
    assert any("IRR" in (item.detail or "") for item in result.evidence)


def test_compound_skill_missing_one_dimension_is_not_full_pass() -> None:
    label = "Capital budgeting, sensitivity and risk analysis, and NPV/IRR calculations"
    result = engine().evaluate_requirement(
        profile(projects=[
            project("Project appraisal", "Performed capital budgeting; calculated NPV"),
        ]),
        req(RequirementType.SKILL, label),
    )
    assert result.status == MatchStatus.UNVERIFIED
    assert result.relevant_unverified_evidence
    assert "Not established" in result.explanation


def test_negative_future_and_substring_are_not_positive_evidence() -> None:
    assert positive_clause("No experience in project finance", "project finance")[0] == 0
    assert positive_clause("Will conduct environmental impact assessment", "EIA")[0] == 0
    assert semantic_strength("flaw", "law") < 0.75
    assert positive_clause("Prepared a net present value calculation", "NPV")[0] >= 0.88


def test_project_title_alone_does_not_prove_a_personal_skill() -> None:
    result = engine().evaluate_requirement(
        profile(projects=[
            project("Financial modelling", "Provided administrative assistance"),
        ]),
        req(RequirementType.SKILL, "Financial modelling"),
    )
    assert result.status == MatchStatus.UNVERIFIED


def test_duration_scope_applies_only_to_explicit_first_clause() -> None:
    source = (
        "More than seven (7) years working experience in the field of agribusiness "
        "programs development and/or Management, and an experience of rendering "
        "agribusiness corporate strategic plan services, demonstrated by two certificates."
    )
    label = (
        "Over 7 years of experience in agribusiness programs development/management "
        "and rendering agribusiness corporate strategic plan services"
    )
    scope = scoped_experience_targets(label, source)
    assert scope is not None
    assert "and/or" in scope[0]
    assert "strategic plan" in scope[1]
    records = [
        project("Agribusiness program management", "Managed agribusiness program management",
                start_date="2010-01", end_date="2020-01"),
        project("Agribusiness corporate strategic plan", "Prepared the corporate strategic plan",
                start_date="2022-01", end_date="2022-06"),
    ]
    result = engine().evaluate_requirement(
        profile(projects=records),
        req(RequirementType.EXPERIENCE, label, minimum_years=7, source_excerpt=source),
    )
    assert result.status == MatchStatus.MATCHED
    assert "10.0" in result.explanation


def test_unfinished_date_is_not_automatically_ongoing() -> None:
    result = engine().evaluate_requirement(
        profile(projects=[
            project("Export logistics", "Led export logistics", start_date="2000-01"),
        ]),
        req(RequirementType.EXPERIENCE, "Export logistics", minimum_years=8),
    )
    assert result.status == MatchStatus.UNVERIFIED
    assert result.relevant_unverified_evidence


def test_two_different_projects_do_not_prove_one_compound_assignment() -> None:
    result = engine().evaluate_requirement(
        profile(projects=[
            project("Food logistics", "Provided export logistics"),
            project("Hospital assessment", "Conducted environmental impact assessment"),
        ]),
        req(
            RequirementType.PROJECT_EXPERIENCE, "Export logistics and EIA",
            normalized_value=None, values_json=["export logistics", "EIA"],
            operator="all_of", minimum_count=1,
        ),
    )
    assert result.status == MatchStatus.UNVERIFIED
    assert "no single assignment" in result.explanation


def test_context_join_is_only_review_evidence() -> None:
    assert record_strength(("Agribusiness", "Corporate strategic plan"),
                           "agribusiness corporate strategic plan") < 0.88


def test_cv_and_duplicate_certificate_cannot_satisfy_two_certificates() -> None:
    cv = SimpleNamespace(
        title="Team Leader CV", original_filename="cv.pdf",
        description="Team Leader completion certificate list", document_type="cv",
    )
    cert = SimpleNamespace(
        title="Team Leader completion certificate", original_filename="one.pdf",
        description="Team Leader assignment", document_type="good_completion_certificate",
    )
    result = engine().evaluate_requirement(
        profile(documents=[cv, cert, cert]),
        req(RequirementType.DOCUMENT, "Two completion certificates as Team Leader",
            normalized_value="Team Leader", minimum_count=2),
    )
    assert result.status == MatchStatus.UNVERIFIED
    assert "Only 1 of 2" in result.explanation


def test_education_only_is_not_credible_for_role_with_mandatory_domain() -> None:
    person = profile()
    person.education = [SimpleNamespace(
        id=uuid.uuid4(), degree_level=SimpleNamespace(value="master"),
        degree_name="Master in Economics", field_of_study="Economics",
        institution="University",
    )]
    requirements = [
        req(RequirementType.EDUCATION, "Economics", minimum_degree_level="master"),
        req(RequirementType.EXPERIENCE, "Export logistics", minimum_years=7),
    ]
    result = engine().evaluate(person, requirements, "Lead consultant")
    assert result.domain_evidence_required
    assert result.domain_evidence_count == 0
    assert result.supporting_requirement_count == 1
    assert staffing_class(result) == "partial"


def test_comparable_project_title_supports_review_not_verified_skill() -> None:
    result = engine().evaluate_requirement(
        profile(projects=[project("Export logistics feasibility study", "")]),
        req(RequirementType.SKILL, "Export logistics"),
    )
    assert result.status == MatchStatus.UNVERIFIED
    assert result.relevant_unverified_evidence
    assert result.evidence[0].label == "Export logistics feasibility study"
