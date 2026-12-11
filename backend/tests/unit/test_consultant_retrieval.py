import uuid
from types import SimpleNamespace
from typing import cast

from app.services.consultant_retrieval import (
    RetrievalHit,
    evidence_records,
    fuse_rankings,
    labeled_retrieval_metrics,
    query_terms,
    shortlist_metrics,
    summarize_shadow_recall,
)
from app.services.matching import PersonProfile


def _record(**fields: object) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), **fields)


def test_index_contains_individual_evidence_not_contact_details() -> None:
    person_id = uuid.uuid4()
    profile = cast(
        PersonProfile,
        SimpleNamespace(
            person=SimpleNamespace(
                id=person_id,
                primary_email="confidential@example.org",
                primary_phone="+250 700 000 000",
                display_name="Test Person",
            ),
            skills=[_record(name="Soil testing", notes="Laboratory analysis", years_experience=4)],
            education=[
                _record(
                    degree_level=SimpleNamespace(value="master"),
                    degree_name="MSc", field_of_study="Agricultural Economics",
                )
            ],
            certifications=[],
            employment=[],
            projects=[
                _record(
                    project_name="Soil quality survey", role="Analyst", sector="Agriculture",
                    description="Soil sampling", responsibilities=None, outcomes=None,
                    skills_summary=None, country="Rwanda",
                )
            ],
        ),
    )
    records = evidence_records(profile)
    assert {item.evidence_type for item in records} == {"skill", "education", "project"}
    assert all(item.person_id == person_id for item in records)
    assert any("Agricultural Economics" in item.content for item in records)
    assert all("confidential@example.org" not in item.content for item in records)
    assert all("+250 700" not in item.content for item in records)


def test_evidence_hash_changes_with_content() -> None:
    profile = cast(
        PersonProfile,
        SimpleNamespace(
            person=SimpleNamespace(id=uuid.uuid4()),
            skills=[_record(name="Accounting", notes=None, years_experience=None)],
            education=[], certifications=[], employment=[], projects=[],
        ),
    )
    first = evidence_records(profile)[0].digest
    profile.skills[0].name = "Auditing"
    second = evidence_records(profile)[0].digest
    assert first != second


def test_query_terms_filter_boilerplate_but_preserve_specific_skills() -> None:
    terms = query_terms(
        "Consultant required with five years experience in soil testing and laboratory analysis"
    )
    assert {"soil", "testing", "laboratory", "analysis"}.issubset(terms)
    assert "consultant" not in terms
    assert "experience" not in terms


def test_shadow_recall_never_modifies_baseline_rankings() -> None:
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    baseline = [a, b, c]
    assert summarize_shadow_recall(baseline, {a, c}) == (2, 3)
    assert baseline == [a, b, c]


def test_shortlist_budgets_show_gains_hidden_at_large_cutoffs() -> None:
    a, b, c, d = (uuid.uuid4() for _ in range(4))
    rows = shortlist_metrics(
        [a, b], [c, a, d, b], [a, b, c, d], eligible={a, b}, cutoffs=(2, 4),
    )
    assert rows[0]["lexical_retained"] == 1
    assert rows[0]["hybrid_retained"] == 2
    assert rows[0]["hybrid_eligible"] == 2
    assert rows[1]["lexical_retained"] == rows[1]["hybrid_retained"] == 2


def test_independent_labels_exclude_unjudged_people_from_precision_denominator() -> None:
    a, b, c, d = (uuid.uuid4() for _ in range(4))
    result = labeled_retrieval_metrics([a, b, c], {a: True, b: False, d: True}, 3)
    assert result == {
        "retrieved": 3, "judged_retrieved": 2, "relevant_retrieved": 1,
        "total_judged": 3, "total_relevant": 2,
    }


def test_sparse_coverage_does_not_let_vector_score_dominate_keyword_retrieval() -> None:
    a, b, c = (uuid.uuid4() for _ in range(3))
    lexical = [
        RetrievalHit(a, 0.01, "project", uuid.uuid4(), "Evidence A"),
        RetrievalHit(b, 0.009, "project", uuid.uuid4(), "Evidence B"),
    ]
    semantic = [RetrievalHit(c, 0.99, "skill", uuid.uuid4(), "Evidence C")]
    sparse = fuse_rankings(lexical, semantic, limit=2, embedded_fraction=0.09)
    assert [item.person_id for item in sparse] == [a, b]
    assert fuse_rankings(lexical, [], limit=2, embedded_fraction=0) == lexical
    assert fuse_rankings([], semantic, limit=2, embedded_fraction=0.09) == semantic


def test_rank_fusion_rewards_agreement_and_uses_no_raw_score_addition() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    first = RetrievalHit(a, 100, "project", uuid.uuid4(), "A")
    second = RetrievalHit(b, 1, "project", uuid.uuid4(), "B")
    semantic = [RetrievalHit(b, 0.8, "skill", uuid.uuid4(), "B")]
    fused = fuse_rankings([first, second], semantic, limit=2, embedded_fraction=1)
    assert fused[0].person_id == b
