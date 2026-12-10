from app.schemas.opportunity import ExtractedOpportunity
from app.services.source_grounding import (
    reconcile_preferred_requirements,
    reconcile_source_roles,
    review_source_requirements,
    staffing_headings,
)

SOURCE = """6.2. Key Technical Required Experts: Team Leader
The firm or company should have:
Lead consultant
The lead consultant should ideally have at least a Masters degree in agribusiness.
More than 7 years working experience in agribusiness.
Financial Analyst / Economist
Qualifications: Minimum BSc Degree in finance.
Experience: 10+ years in project finance.
Logistics Infrastructure Specialist
Qualifications: Masters degree in logistics.
Regulatory and Compliance Specialist
Qualifications: BSc in international trade laws.
Environmental and Social Safeguards Specialist
Qualifications: Degree in Environmental Science.
"""


def _extracted(titles: list[str]) -> ExtractedOpportunity:
    return ExtractedOpportunity.model_validate({
        "summary": "Staffing",
        "roles": [{"title": title} for title in titles],
    })


def test_key_expert_heading_alias_is_one_slot_not_two() -> None:
    titles = [
        "Lead Consultant", "Team Leader / Lead Consultant",
        "Financial Analyst / Economist", "Logistics Infrastructure Specialist",
        "Regulatory and Compliance Specialist", "Environmental and Social Safeguards Specialist",
    ]
    result, count = reconcile_source_roles(_extracted(titles), SOURCE)
    assert count == 1
    assert len(result.roles) == 5
    assert len(staffing_headings(SOURCE)) == 5
    assert not review_source_requirements(result, SOURCE).missing_role_headings


def test_independently_listed_roles_not_merged() -> None:
    source = """Key Technical Required Experts: Team Leader
Team Leader
Qualifications: Masters degree.
Lead Consultant
Qualifications: Bachelors degree.
"""
    original = _extracted(["Team Leader / Lead Consultant", "Team Leader", "Lead Consultant"])
    result, count = reconcile_source_roles(original, source)
    assert count == 0
    assert len(result.roles) == 3


def test_missing_role_and_wrong_numeric_threshold_flagged() -> None:
    original = ExtractedOpportunity.model_validate({
        "summary": "Staffing",
        "roles": [{
            "title": "Financial Analyst / Economist",
            "requirements": [{
                "label": "5 years in project finance",
                "requirement_type": "experience",
                "minimum_years": 5,
                "source_excerpt": "Experience: 10+ years in project finance.",
            }],
        }],
    })
    report = review_source_requirements(original, SOURCE)
    assert report.mandatory_review == 1
    assert report.unsupported_excerpt == 1
    assert len(report.missing_role_headings) == 4


def test_explicit_ideal_degree_is_not_mandatory() -> None:
    quote = "The lead consultant should ideally have at least a Masters degree in agribusiness."
    original = ExtractedOpportunity.model_validate({
        "summary": "Staffing",
        "roles": [{"title": "Lead consultant", "requirements": [{
            "label": "Masters degree in agribusiness",
            "requirement_type": "education",
            "importance": "mandatory",
            "source_excerpt": quote,
        }]}],
    })
    corrected, count = reconcile_preferred_requirements(original, SOURCE)
    assert count == 1
    assert corrected.roles[0].requirements[0].importance.value == "preferred"


def test_hard_or_unanchored_degree_is_not_demoted() -> None:
    quote = "The lead consultant should ideally have a Masters degree and must hold a BSc."
    original = ExtractedOpportunity.model_validate({
        "summary": "Staffing",
        "roles": [{"title": "Lead consultant", "requirements": [{
            "label": "BSc",
            "requirement_type": "education",
            "importance": "mandatory",
            "source_excerpt": quote,
        }]}],
    })
    for source in (quote, SOURCE):
        result, count = reconcile_preferred_requirements(original, source)
        assert count == 0
        assert result.roles[0].requirements[0].importance.value == "mandatory"
