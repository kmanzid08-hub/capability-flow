from app.schemas.opportunity import ExtractedOpportunity
from app.services.requirement_deduplication import reconcile_duplicate_requirements
from app.services.requirement_normalization import (
    normalize_requirement_fields,
    normalize_requirement_type,
)
from app.services.source_grounding import reconcile_preferred_requirements

DEGREE = (
    "The lead consultant should ideally have at least a Masters degree in agricultural "
    "economics, agribusiness, Economics, Business Management and other related fields"
)
CERT = (
    "Experience of rendering agribusiness corporate strategic plan services, "
    "demonstrated by two certificates of rendered services from competent authorities"
)


def _opportunity(requirements: list[dict]) -> ExtractedOpportunity:
    return ExtractedOpportunity.model_validate({
        "summary": "Consultancy",
        "roles": [{"title": "Lead consultant", "requirements": requirements}],
    })


def test_alias_extraction_does_not_double_score_degree_and_certificates() -> None:
    original = _opportunity([
        {
            "requirement_type": "education", "label": "Masters degree in agribusiness",
            "minimum_degree_level": "master", "source_excerpt": DEGREE,
        },
        {
            "requirement_type": "education",
            "label": "Masters degree in agricultural economics, agribusiness, Economics",
            "minimum_degree_level": "master", "operator": "one_of",
            "source_excerpt": DEGREE, "weight": 2,
        },
        {
            "requirement_type": "document",
            "label": "Two certificates of rendered services",
            "source_excerpt": CERT, "minimum_count": 2,
        },
        {
            "requirement_type": "document",
            "label": "Two certificates of rendered services for agribusiness strategic planning",
            "source_excerpt": CERT, "minimum_count": 2, "weight": 3,
        },
        {
            "requirement_type": "experience",
            "label": "Experience in corporate strategic planning",
            "source_excerpt": CERT, "normalized_value": "corporate strategic planning",
        },
    ])
    source = DEGREE + "\n" + CERT
    preferred, _ = reconcile_preferred_requirements(original, source)
    result, count = reconcile_duplicate_requirements(preferred, source)
    assert count == 2
    assert len(result.roles[0].requirements) == 3
    degree, cert, experience = result.roles[0].requirements
    assert degree.importance.value == "preferred"
    assert degree.weight == 2
    assert cert.minimum_count == 2
    assert cert.weight == 3
    assert experience.requirement_type.value == "experience"
    _, values, operator = normalize_requirement_fields(degree)
    assert values and "Business Management" in values and operator == "one_of"
    again, count = reconcile_duplicate_requirements(result, source)
    assert count == 0 and again == result


def test_different_duration_and_document_thresholds_preserved() -> None:
    quote = "Two certificates of rendered services and five years of experience."
    original = _opportunity([
        {"requirement_type": "document", "label": "Certificates of rendered services",
         "minimum_count": 2, "source_excerpt": quote},
        {"requirement_type": "document", "label": "Certificates of rendered services",
         "minimum_count": 3, "source_excerpt": quote},
        {"requirement_type": "experience", "label": "Experience in advisory work",
         "minimum_years": 5, "source_excerpt": quote},
        {"requirement_type": "experience", "label": "Experience in advisory work",
         "minimum_years": 7, "source_excerpt": quote},
    ])
    result, count = reconcile_duplicate_requirements(original, quote)
    assert count == 0 and result == original


def test_separate_scoring_and_unanchored_items_not_merged() -> None:
    quote = "Experience in auditing financial statements: 10 points."
    original = _opportunity([
        {"requirement_type": "experience", "label": "Experience in auditing",
         "normalized_value": "auditing", "source_excerpt": quote},
        {"requirement_type": "experience", "label": "Experience in auditing",
         "normalized_value": "auditing", "source_excerpt": quote},
    ])
    for source in (quote, "Other text"):
        result, count = reconcile_duplicate_requirements(original, source)
        assert count == 0 and result == original


def test_same_excerpt_does_not_merge_distinct_subjects_or_compound_operators() -> None:
    quote = "Must have skills in Python and PostgreSQL."
    original = _opportunity([
        {"requirement_type": "skill", "label": "Python", "normalized_value": "Python",
         "source_excerpt": quote},
        {"requirement_type": "skill", "label": "PostgreSQL",
         "normalized_value": "PostgreSQL", "source_excerpt": quote},
    ])
    result, count = reconcile_duplicate_requirements(original, quote)
    assert count == 0 and result == original


def test_certificate_mention_does_not_replace_duration_requirement() -> None:
    req = _opportunity([{
        "requirement_type": "experience",
        "label": (
            "Seven years of advisory experience demonstrated by certificates of rendered services"
        ),
        "minimum_years": 7,
        "source_excerpt": CERT,
    }]).roles[0].requirements[0]
    assert normalize_requirement_type(req).value == "experience"
