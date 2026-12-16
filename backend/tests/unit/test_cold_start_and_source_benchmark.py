"""Independent, synthetic judgments based on common tender clause structures.

No production consultant data and no model-generated qualification labels.
Expected outcomes are fixed before calling the matching engine.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.main import configure_application_logging
from app.models.opportunity_enums import MatchStatus, RequirementImportance, RequirementType
from app.services.embedding_readiness import permanent_query_failure, wait_for_embedding_service
from app.services.evidence_reasoning import documentary_proof_subject, duration_is_strict
from app.services.matching import MatchingEngine, PersonProfile
from app.services.requirement_deduplication import linked_proof_groups

# Synthetic clause with the same structure as a reviewed procurement criterion:
# independent duration, relevant strategic-planning experience, and its proof.
SOURCE = (
    "More than seven (7) years working experience in rural development management, "
    "and an experience of rendering agricultural strategic plan services, "
    "demonstrated by two (2) certificates of rendered services from competent authorities."
)
SUBJECT = "agricultural strategic plan"


def requirement(kind: RequirementType, label: str, **overrides: object) -> SimpleNamespace:
    fields: dict[str, object] = {
        "id": uuid.uuid4(),
        "requirement_type": kind,
        "importance": RequirementImportance.MANDATORY,
        "label": label,
        "normalized_value": None,
        "values_json": None,
        "minimum_years": None,
        "minimum_count": None,
        "minimum_degree_level": None,
        "operator": "match",
        "weight": 1.0,
        "evidence_required": False,
        "source_excerpt": SOURCE,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def project(title: str, start: str, end: str) -> SimpleNamespace:
    return SimpleNamespace(
        project_name=title, role="Consultant", sector=None, description=title,
        responsibilities=title, outcomes=None, skills_summary=None,
        start_date=start, end_date=end, client_name="Synthetic client", is_current=False,
    )


def certificate(index: int, subject: str = SUBJECT) -> SimpleNamespace:
    return SimpleNamespace(
        title=f"Completion certificate: {subject} assignment {index}",
        description=f"Completed {subject} services",
        original_filename=f"proof-{index}.pdf",
        document_type="good_completion_certificate",
        education_id=None, certification_id=None,
    )


def person(*, projects=None, documents=None, education=None, skills=None) -> PersonProfile:
    return PersonProfile(
        person=SimpleNamespace(id=uuid.uuid4(), professional_title="Consultant", summary=None),
        skills=skills or [], education=education or [], certifications=[],
        employment=[], projects=projects or [], documents=documents or [],
    )


def engine() -> MatchingEngine:
    return MatchingEngine(None, uuid.uuid4())  # type: ignore[arg-type]


def test_source_proof_scope_and_separate_duration() -> None:
    years = requirement(
        RequirementType.EXPERIENCE, "More than 7 years in rural development management",
        normalized_value="rural development management", minimum_years=7,
    )
    experience = requirement(
        RequirementType.EXPERIENCE, "Experience in agricultural strategic plan",
        normalized_value=SUBJECT,
    )
    proof = requirement(RequirementType.DOCUMENT, "Two certificates of rendered services",
                        minimum_count=2)
    assert documentary_proof_subject(SOURCE) == SUBJECT
    assert linked_proof_groups([years, experience, proof], SOURCE) == {
        experience.id: experience.id, proof.id: experience.id,
    }
    assert linked_proof_groups([years, proof], SOURCE) == {}
    assert duration_is_strict(years.label, SOURCE, 7)
    assert not duration_is_strict("Ten years", "At least ten years", 10)
    assert not duration_is_strict("Strategic plan experience", SOURCE, 7)


@pytest.mark.parametrize(
    ("documents", "expected"),
    [
        ([], MatchStatus.UNVERIFIED),
        ([certificate(1), certificate(2, "road resurfacing")], MatchStatus.UNVERIFIED),
        ([certificate(1), certificate(1)], MatchStatus.UNVERIFIED),
        ([certificate(1, "road resurfacing"), certificate(2, "hospital construction")],
         MatchStatus.UNVERIFIED),
        ([certificate(1), certificate(2)], MatchStatus.MATCHED),
    ],
)
def test_certificate_judgments_are_not_generated_by_the_matcher(documents, expected) -> None:
    proof = requirement(RequirementType.DOCUMENT, "Two certificates of rendered services",
                        minimum_count=2)
    outcome = engine().evaluate_requirement(person(documents=documents), proof)
    assert outcome.status == expected


@pytest.mark.parametrize(
    ("end", "expected"),
    [
        ("2016-01", MatchStatus.PARTIAL),
        ("2017-01", MatchStatus.PARTIAL),
        ("2017-02", MatchStatus.MATCHED),
        ("2020-01", MatchStatus.MATCHED),
    ],
)
def test_strict_duration_judgments(end, expected) -> None:
    years = requirement(
        RequirementType.EXPERIENCE, "More than 7 years in rural development management",
        normalized_value="rural development management", minimum_years=7,
    )
    result = engine().evaluate_requirement(
        person(projects=[project("rural development management", "2010-01", end)]), years,
    )
    assert result.status == expected


def test_combined_scoring_keeps_failed_duration_and_unverified_proof_separate() -> None:
    years = requirement(
        RequirementType.EXPERIENCE, "More than 7 years in rural development management",
        normalized_value="rural development management", minimum_years=7,
    )
    experience = requirement(
        RequirementType.EXPERIENCE, "Experience in agricultural strategic plan",
        normalized_value=SUBJECT,
    )
    proof = requirement(RequirementType.DOCUMENT, "Two certificates of rendered services",
                        minimum_count=2)
    reqs = [years, experience, proof]
    groups = linked_proof_groups(reqs, SOURCE)
    profiles = [
        (person(projects=[
            project("rural development management", "2010-01", "2020-01"),
            project(SUBJECT, "2021-01", "2021-08"),
        ], documents=[certificate(1), certificate(2)]), False, False),
        (person(projects=[
            project("rural development management", "2010-01", "2017-01"),
            project(SUBJECT, "2021-01", "2021-08"),
        ], documents=[certificate(1), certificate(2)]), True, False),
        (person(projects=[
            project("rural development management", "2010-01", "2020-01"),
            project(SUBJECT, "2021-01", "2021-08"),
        ], documents=[certificate(1)]), False, True),
    ]
    for profile, failed, unverified in profiles:
        result = engine().evaluate(profile, reqs, proof_groups=groups)
        assert result.mandatory_failed is failed
        assert result.mandatory_unverified is unverified
        assert len(result.requirement_results) == 3


def _mock_health(responses):
    client = AsyncMock()
    client.get.side_effect = responses
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=None)
    return context, client


@pytest.mark.asyncio
async def test_cold_start_recovers_after_503_and_transport_timeout() -> None:
    context, client = _mock_health([
        httpx.Response(503),
        httpx.ReadTimeout("cold service"),
        httpx.Response(200, json={"status": "ok", "model": "expected"}),
    ])
    with (
        patch("app.services.embedding_readiness.httpx.AsyncClient", return_value=context),
        patch("app.services.embedding_readiness.asyncio.sleep", new=AsyncMock()),
    ):
        report = await wait_for_embedding_service("https://example.test", "expected")
    assert report["status"] == "ready" and report["attempts"] == 3
    assert client.get.await_count == 3
    client.get.assert_awaited_with("https://example.test/health")


@pytest.mark.asyncio
async def test_wrong_model_and_deadline_fail_closed() -> None:
    context, _ = _mock_health([
        httpx.Response(200, json={"status": "ok", "model": "wrong"}),
    ])
    with patch("app.services.embedding_readiness.httpx.AsyncClient", return_value=context):
        assert (await wait_for_embedding_service("https://example.test", "expected"))[
            "status"
        ] == "model_mismatch"
    context, client = _mock_health([])
    # A server that never becomes ready is bounded.
    async def never_ready(*args, **kwargs):
        await asyncio.sleep(30)

    client.get.side_effect = never_ready
    with patch("app.services.embedding_readiness.httpx.AsyncClient", return_value=context):
        report = await wait_for_embedding_service(
            "https://example.test", "expected", budget_seconds=0.02,
        )
    assert report["status"] == "timeout"


def test_transient_query_error_does_not_disable_later_roles() -> None:
    request = httpx.Request("POST", "https://example.test/embed")
    for code in (429, 503, 504):
        assert not permanent_query_failure(httpx.HTTPStatusError(
            "transient", request=request, response=httpx.Response(code),
        ))
    assert not permanent_query_failure(TimeoutError())
    assert permanent_query_failure(httpx.HTTPStatusError(
        "unauthorized", request=request, response=httpx.Response(401),
    ))
    assert permanent_query_failure(ValueError("Self-hosted embedding model mismatch"))


def test_application_logging_is_info_and_idempotent() -> None:
    logger = logging.getLogger("app")
    saved = (logger.level, logger.propagate, list(logger.handlers))
    try:
        logger.handlers.clear()
        configure_application_logging()
        configure_application_logging()
        assert logger.getEffectiveLevel() == logging.INFO
        assert len(logger.handlers) == 1
        assert not logger.propagate
    finally:
        logger.setLevel(saved[0])
        logger.propagate = saved[1]
        logger.handlers[:] = saved[2]


def test_independent_weight_metrics_and_unjudged_candidates() -> None:
    from scripts.evaluate_retrieval_labels import evaluate

    first, second, third = (str(uuid.uuid4()) for _ in range(3))
    role_id = str(uuid.uuid4())
    export = {
        "analysis_id": "test-analysis",
        "roles": [{
            "role_id": role_id, "role": "Expert",
            "benchmark": {"lexical": [first, second, third], "hybrid": [second, first, third]},
            "weight_trials": [{"max_semantic_weight": 0.25, "ranking": [first, third, second]}],
        }],
    }
    labels = {
        "analysis_id": "test-analysis",
        "review_labels": {role_id: {first: True, second: False, third: None}},
    }
    rows = evaluate(export, labels)
    assert {row["method"] for row in rows} == {
        "lexical", "hybrid", "semantic_weight_0.25",
    }
    assert all(row["judgment_coverage"] == pytest.approx(2 / 3) for row in rows)
    assert all(row["judged_precision"] == 0.5 for row in rows)
    assert all(row["judged_recall"] == 1.0 for row in rows)
    with pytest.raises(ValueError, match="different analysis"):
        evaluate(export, {**labels, "analysis_id": "wrong"})


@pytest.mark.parametrize("reverse", [True, False])
def test_matching_degree_with_its_own_proof_wins(reverse: bool) -> None:
    degrees = [
        SimpleNamespace(
            id=uuid.uuid4(), degree_level=SimpleNamespace(value=level),
            field_of_study="Economics", degree_name="Economics",
        ) for level in ("doctorate", "master")
    ]
    proof = certificate(1)
    proof.education_id = degrees[1].id
    req = requirement(
        RequirementType.EDUCATION, "Economics", minimum_degree_level="master",
        normalized_value="Economics", evidence_required=True,
    )
    profile = person(education=degrees[::-1] if reverse else degrees, documents=[proof])
    result = engine().evaluate_requirement(profile, req)
    assert result.status == MatchStatus.MATCHED
    assert result.evidence[-1].source == "document"
    proof.education_id = uuid.uuid4()
    assert engine().evaluate_requirement(profile, req).status == MatchStatus.UNVERIFIED


def test_expired_certificate_cannot_hide_renewal_or_share_its_proof() -> None:
    req = requirement(
        RequirementType.CERTIFICATION, "CPA", normalized_value="CPA", evidence_required=True,
    )
    proof = certificate(2)
    profile = person(documents=[proof])
    old, new = uuid.uuid4(), uuid.uuid4()
    profile.certifications.extend([
        SimpleNamespace(id=old, name="CPA", issuer="A", expiry_date="2019-01-01"),
        SimpleNamespace(id=new, name="CPA", issuer="B", expiry_date="2099-01-01"),
    ])
    proof.certification_id = old
    assert engine().evaluate_requirement(profile, req).status == MatchStatus.UNVERIFIED
    proof.certification_id = new
    assert engine().evaluate_requirement(profile, req).status == MatchStatus.MATCHED
    profile.certifications.pop()
    assert engine().evaluate_requirement(profile, req).status == MatchStatus.PARTIAL


@pytest.mark.asyncio
async def test_shadow_probe_never_holds_up_a_role() -> None:
    from app.services.embedding_readiness import shadow_query_ready

    report: dict[str, object] = {}
    ready = asyncio.Event()

    async def probe() -> dict[str, object]:
        await ready.wait()
        return {"status": "ready"}

    task = asyncio.create_task(probe())
    assert not shadow_query_ready(task, report)
    assert not task.cancelled()
    ready.set()
    await task
    assert shadow_query_ready(task, report)
    assert report["embedding_readiness"] == {"status": "ready"}


@pytest.mark.asyncio
async def test_sections_share_discovery_but_not_answers() -> None:
    from app.services.ai_fallback import FallbackAI

    fallback = FallbackAI(MagicMock(groq_api_key="test", groq_model="openai/gpt-oss-120b"))
    client = MagicMock()
    client.models.list = AsyncMock(
        return_value=SimpleNamespace(data=[SimpleNamespace(id="openai/gpt-oss-120b")])
    )
    generate = AsyncMock(return_value={})
    with (
        patch("app.services.ai_fallback.AsyncOpenAI", return_value=client),
        patch.object(fallback, "_groq_structured_with_retry", generate),
    ):
        for section in ("one", "two"):
            await fallback._generate_groq(
                system_prompt="test", user_prompt=section, schema={}, max_tokens=12,
                mode="opportunity",
            )
    assert generate.await_count == 2
    assert client.models.list.await_count == 1
