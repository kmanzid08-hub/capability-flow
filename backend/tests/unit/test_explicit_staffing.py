from app.models.opportunity_enums import RequirementImportance, RequirementType
from app.schemas.opportunity import ExtractedOpportunity
from app.services.explicit_staffing import (
    confirmed_scored_roster,
    reconcile_explicit_staffing,
)


SCHEDULE = """Qualifications of the staff (70 marks).
An audit manager/Team leader (30 pts);
- Must have Bachelor's in Auditing, Finance, or, Accounting; (10 marks)
-Must have CPA or ACCA (Please attach the completion certificates) (5 marks);
- He or She must be a member of ICPAR with a supporting valid certificate to practice. (5 marks).
-He/She must have professional experience in auditing proven by two good completion
certificates (10 marks);
Senior auditor (No 1)/20pts.
Must have a bachelor's degree in Auditing; Finance or Accounting (10 marks).
Must have CPA or ACCA (Please attach the certificates) (4 marks)
He/She must be a member of ICPAR with a supporting valid certificate to practice.
(4 marks).
Must have at least three (3) years of professional experience in auditing
proven by a signed CV (2 marks)
Senior auditor (No 2); (20 pts)
Must have a bachelor's degree in Auditing; Finance or Accounting. (10 pts).
Must have CPA or ACCA (Please attach the certificates) (4 pts)
He/She must be a member of ICPAR with a supporting valid certificate to practice.
(4 Pts)
Must have at least three (3) years of professional experience in auditing
proven by a signed CV (2 Pts);
B. Adequacy of the methodology (30 Pts).
"""
SOURCE = (
    "TITLE OF THE TENDER: Financial audit assignment\n"
    + SCHEDULE
    + "\nGeneral conditions and standard contract forms.\n"
    + "The estimated number of key personnel is: Three (3) experts\n"
    + "2.Qualifications of the staff (70 Pts).\n"
    + SCHEDULE.replace("He or She", "He/She")
)


def _extracted() -> ExtractedOpportunity:
    return ExtractedOpportunity.model_validate({
        "summary": "Generic procurement conditions",
        "roles": [
            {"title": "Audit Consultant", "quantity": 1},
            {"title": "Audit Manager", "quantity": 1},
            {"title": "Team Leader", "quantity": 1},
            {"title": "Senior Auditor", "quantity": 2},
            {"title": "Senior auditor (No 1)", "quantity": 1},
            {"title": "Senior auditor (No 2)", "quantity": 1},
        ],
        "team_requirements": [],
    })


def test_repeated_explicit_schedule_corrects_aliases_and_preserves_numbered_roles() -> None:
    roster = confirmed_scored_roster(SOURCE)
    assert roster is not None
    assert [role.points for role in roster] == [30, 20, 20]
    result = reconcile_explicit_staffing(_extracted(), SOURCE)
    assert len(result.roles) == 3
    assert sum(role.quantity for role in result.roles) == 3
    assert [role.title.casefold() for role in result.roles] == [
        "audit manager/team leader", "senior auditor (no 1)", "senior auditor (no 2)"
    ]
    assert result.title == "Financial audit assignment"
    assert "Audit Consultant" not in [role.title for role in result.roles]
    manager = result.roles[0]
    degree = next(
        req for req in manager.requirements if req.requirement_type == RequirementType.EDUCATION
    )
    assert degree.values == ["Auditing", "Finance", "Accounting"]
    assert degree.minimum_degree_level == "bachelor"
    certification = next(
        req for req in manager.requirements
        if req.requirement_type == RequirementType.CERTIFICATION
    )
    assert certification.values == ["CPA", "ACCA"]
    assert certification.evidence_required
    assert any(
        req.requirement_type == RequirementType.DOCUMENT and req.minimum_count == 2
        for req in manager.requirements
    )
    assert any(
        req.requirement_type == RequirementType.CUSTOM and "valid certificate" in req.label
        for req in manager.requirements
    )
    for role in result.roles[1:]:
        assert any(
            req.requirement_type == RequirementType.EXPERIENCE
            and req.minimum_years == 3
            and req.normalized_value == "auditing"
            for req in role.requirements
        )
        assert any(req.label == "Verify a signed CV" for req in role.requirements)
    assert all(
        req.source_excerpt and req.importance == RequirementImportance.MANDATORY
        for role in result.roles for req in role.requirements
    )
    assert [sum(req.weight for req in role.requirements) for role in result.roles] == [
        30.0, 20.0, 20.0
    ]


def test_roster_not_overridden_by_estimate_without_complete_corroboration() -> None:
    original = _extracted()
    single = "The estimated number of key personnel is: Three (3) experts\n" + SCHEDULE
    assert confirmed_scored_roster(single) is None
    assert reconcile_explicit_staffing(original, single) is original
    assert confirmed_scored_roster(SOURCE.replace("Three (3)", "Four (4)")) is None


def test_conflicting_qualification_schedules_require_review_not_automatic_rewrite() -> None:
    inconsistent = (
        "The estimated number of key personnel is: Three (3) experts\n"
        + SCHEDULE + "\n" + SCHEDULE.replace("three (3) years", "five (5) years")
    )
    assert confirmed_scored_roster(inconsistent) is None
    assert confirmed_scored_roster(SOURCE.replace("(10 marks)", "(9 marks)", 1)) is None


def test_staff_wide_conditions_remain_reviewable_not_extra_roles() -> None:
    source = (
        "QUALIFICATIONS, SKILLS, AND TEAMWORK\n"
        "Required skills:\n"
        "Demonstrated experience on internationally funded projects;\n"
        "Teamwork (requirement of auditing firm staff):\n"
        "Good interpersonal skills;\n"
        "General and Specific experience of the firm.\n"
        + SOURCE.replace("TITLE OF THE TENDER: Financial audit assignment\n", "")
    )
    result = reconcile_explicit_staffing(_extracted(), source)
    assert len(result.roles) == 3
    assert len(result.team_requirements) == 2
    assert all(
        req.requirement_type == RequirementType.CUSTOM and req.source_excerpt
        for req in result.team_requirements
    )
