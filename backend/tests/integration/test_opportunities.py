from datetime import UTC, datetime
from io import BytesIO
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from docx import Document

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai_job import AIJob
from app.models.opportunity import OpportunityAnalysis
from app.models.opportunity_enums import AnalysisStatus
from app.schemas.opportunity import ExtractedOpportunity
from app.services.opportunities import OpportunityService


async def register(client: AsyncClient, suffix: str) -> dict[str, str]:
    response = await client.post(
        "/api/v1/auth/register-organization",
        json={
            "organization_name": f"Opportunity {suffix}",
            "organization_slug": f"opportunity-{suffix}",
            "full_name": f"Owner {suffix}",
            "email": f"opportunity-{suffix}@example.com",
            "password": "correct-horse-battery-staple",
        },
    )
    assert response.status_code == 201
    return response.json()


def headers(registration: dict[str, str]) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {registration['access_token']}",
        "X-Organization-ID": registration["organization_id"],
    }


async def create_person_with_capabilities(client: AsyncClient, registration: dict[str, str]) -> str:
    person = await client.post(
        "/api/v1/people",
        headers=headers(registration),
        json={
            "first_name": "Amina",
            "last_name": "Kamanzi",
            "professional_title": "Senior Data Engineer",
            "availability_status": "available",
            "profile_status": "active",
        },
    )
    assert person.status_code == 201
    person_id = person.json()["id"]
    assert (
        await client.post(
            f"/api/v1/people/{person_id}/skills",
            headers=headers(registration),
            json={"name": "Python", "proficiency": "expert", "years_experience": 8},
        )
    ).status_code == 201
    assert (
        await client.post(
            f"/api/v1/people/{person_id}/skills",
            headers=headers(registration),
            json={"name": "PostgreSQL", "proficiency": "advanced", "years_experience": 7},
        )
    ).status_code == 201
    assert (
        await client.post(
            f"/api/v1/people/{person_id}/education",
            headers=headers(registration),
            json={
                "degree_level": "master",
                "degree_name": "MSc Computer Science",
                "field_of_study": "Computer Science",
                "institution": "Example University",
            },
        )
    ).status_code == 201
    return person_id


async def test_opportunity_is_tenant_scoped(client: AsyncClient) -> None:
    first = await register(client, "first")
    second = await register(client, "second")
    created = await client.post(
        "/api/v1/opportunities",
        headers=headers(first),
        json={"title": "Digital platform tender"},
    )
    assert created.status_code == 201
    opportunity_id = created.json()["id"]
    assert (
        await client.get(
            f"/api/v1/opportunities/{opportunity_id}",
            headers=headers(first),
        )
    ).status_code == 200
    assert (
        await client.get(
            f"/api/v1/opportunities/{opportunity_id}",
            headers=headers(second),
        )
    ).status_code == 404


async def test_ai_extraction_matching_and_team_generation(client: AsyncClient) -> None:
    registration = await register(client, "analysis")
    person_id = await create_person_with_capabilities(client, registration)
    opportunity = await client.post(
        "/api/v1/opportunities",
        headers=headers(registration),
        json={"title": "Data engineering assignment"},
    )
    assert opportunity.status_code == 201
    opportunity_id = opportunity.json()["id"]
    source = await client.post(
        f"/api/v1/opportunities/{opportunity_id}/sources/text",
        headers=headers(registration),
        json={
            "text": (
                "We need one Senior Data Engineer with Python, PostgreSQL and "
                "a Master's degree in Computer Science."
            )
        },
    )
    assert source.status_code == 201
    extracted = ExtractedOpportunity.model_validate(
        {
            "summary": "Senior Data Engineer required.",
            "roles": [
                {
                    "title": "Senior Data Engineer",
                    "quantity": 1,
                    "requirements": [
                        {
                            "requirement_type": "skill",
                            "importance": "mandatory",
                            "label": "Python",
                            "normalized_value": "Python",
                            "minimum_years": 5,
                            "weight": 3,
                        },
                        {
                            "requirement_type": "skill",
                            "importance": "mandatory",
                            "label": "PostgreSQL",
                            "normalized_value": "PostgreSQL",
                            "weight": 3,
                        },
                        {
                            "requirement_type": "education",
                            "importance": "mandatory",
                            "label": "Master's in Computer Science",
                            "normalized_value": "Computer Science",
                            "minimum_degree_level": "master",
                            "weight": 3,
                        },
                    ],
                }
            ],
        }
    )
    with patch(
        "app.services.opportunities.GeminiRequirementExtractor.extract",
        new=AsyncMock(return_value=extracted),
    ):
        analyzed = await client.post(
            f"/api/v1/opportunities/{opportunity_id}/analyze",
            headers=headers(registration),
        )
    assert analyzed.status_code == 200, analyzed.text
    assert analyzed.json()["status"] == "complete"
    roles = await client.get(
        f"/api/v1/opportunities/{opportunity_id}/roles",
        headers=headers(registration),
    )
    assert roles.status_code == 200
    role_id = roles.json()[0]["id"]
    matches = await client.get(
        f"/api/v1/opportunities/{opportunity_id}/roles/{role_id}/matches",
        headers=headers(registration),
    )
    assert matches.status_code == 200
    assert matches.json()[0]["person_id"] == person_id
    assert matches.json()[0]["score"] >= 95
    assert matches.json()[0]["mandatory_failed"] is False
    teams = await client.get(
        f"/api/v1/opportunities/{opportunity_id}/teams",
        headers=headers(registration),
    )
    assert teams.status_code == 200
    assert teams.json()[0]["members"][0]["person_id"] == person_id

    team_id = teams.json()[0]["id"]
    selected = await client.post(
        f"/api/v1/opportunities/{opportunity_id}/teams/{team_id}/select",
        headers=headers(registration),
    )
    assert selected.status_code == 200, selected.text
    assert selected.json()["selected_team_id"] == team_id
    assert selected.json()["selected_team_at"] is not None

    pursuing = await client.patch(
        f"/api/v1/opportunities/{opportunity_id}",
        headers=headers(registration),
        json={"status": "pursuing", "internal_notes": "Bid team approved."},
    )
    assert pursuing.status_code == 200, pursuing.text
    assert pursuing.json()["status"] == "pursuing"
    assert pursuing.json()["decision_at"] is not None
    assert pursuing.json()["internal_notes"] == "Bid team approved."

    submitted = await client.patch(
        f"/api/v1/opportunities/{opportunity_id}",
        headers=headers(registration),
        json={"status": "submitted"},
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["status"] == "submitted"
    assert submitted.json()["submitted_at"] is not None

    won = await client.patch(
        f"/api/v1/opportunities/{opportunity_id}",
        headers=headers(registration),
        json={"status": "won", "outcome_notes": "Client issued award notice."},
    )
    assert won.status_code == 200, won.text
    assert won.json()["status"] == "won"
    assert won.json()["outcome_at"] is not None
    assert won.json()["outcome_notes"] == "Client issued award notice."


async def test_submission_requires_selected_team(client: AsyncClient) -> None:
    registration = await register(client, "submission-guard")
    created = await client.post(
        "/api/v1/opportunities",
        headers=headers(registration),
        json={"title": "Guarded submission"},
    )
    assert created.status_code == 201
    opportunity_id = created.json()["id"]

    ready = await client.patch(
        f"/api/v1/opportunities/{opportunity_id}",
        headers=headers(registration),
        json={"status": "ready"},
    )
    assert ready.status_code == 200

    pursuing = await client.patch(
        f"/api/v1/opportunities/{opportunity_id}",
        headers=headers(registration),
        json={"status": "pursuing"},
    )
    assert pursuing.status_code == 200

    submitted = await client.patch(
        f"/api/v1/opportunities/{opportunity_id}",
        headers=headers(registration),
        json={"status": "submitted"},
    )
    assert submitted.status_code == 409


async def test_text_intake_creates_opportunity_and_preserves_source(client: AsyncClient) -> None:
    registration = await register(client, "intake-text")
    response = await client.post(
        "/api/v1/opportunities/intake/text",
        headers=headers(registration),
        json={
            "text": (
                "Digital Health Platform Implementation\n"
                "Reference No: RFP-2026-0042\n"
                "Submission deadline: 2026-10-14\n"
                "The supplier shall provide a senior implementation team."
            )
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    opportunity = body["opportunity"]
    source = body["source"]
    assert opportunity["title"] == "Digital Health Platform Implementation"
    assert opportunity["reference_number"] == "RFP-2026-0042"
    assert opportunity["deadline_at"].startswith("2026-10-14")
    assert source["source_type"] == "pasted_text"

    listed = await client.get(
        f"/api/v1/opportunities/{opportunity['id']}/sources",
        headers=headers(registration),
    )
    assert listed.status_code == 200
    assert listed.json()[0]["id"] == source["id"]


async def test_file_intake_stores_downloadable_snapshot(client: AsyncClient) -> None:
    registration = await register(client, "intake-file")
    content = (
        b"Cybersecurity Advisory Services\n"
        b"Reference: TENDER-2026-9001\n"
        b"Deadline: 2026-11-20\n"
        b"The bidder must provide qualified security specialists."
    )
    response = await client.post(
        "/api/v1/opportunities/intake/file",
        headers=headers(registration),
        files={"file": ("requirements.txt", content, "text/plain")},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    source = body["source"]
    opportunity_id = body["opportunity"]["id"]
    assert source["file_size"] == len(content)

    download = await client.get(
        f"/api/v1/opportunities/{opportunity_id}/sources/{source['id']}/download",
        headers=headers(registration),
    )
    assert download.status_code == 200
    assert download.content == content

    removed = await client.delete(
        f"/api/v1/opportunities/{opportunity_id}/sources/{source['id']}",
        headers=headers(registration),
    )
    assert removed.status_code == 204


async def test_docx_intake_survives_parser_closing_its_stream(client: AsyncClient) -> None:
    """Regression: DOCX ingestion must not close the source storage stream."""
    registration = await register(client, "docx-stream")
    document = Document()
    document.add_paragraph(
        "Terms of reference for a financial audit of a cooling initiative. "
        "The consultant must be an accredited auditor with five years of experience."
    )
    buffer = BytesIO()
    document.save(buffer)
    response = await client.post(
        "/api/v1/opportunities/intake/file",
        headers=headers(registration),
        files={
            "file": (
                "RFP AUDIT FOR RWANDA COOLING INITIATIVE.docx",
                buffer.getvalue(),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["source"]["source_type"] == "docx"
    assert data["source"]["file_size"] > 0
    sources = await client.get(
        f"/api/v1/opportunities/{data['opportunity']['id']}/sources",
        headers=headers(registration),
    )
    assert sources.status_code == 200
    assert len(sources.json()) == 1


async def test_analysis_retry_reuses_verified_chunks_after_provider_outage(
    client: AsyncClient,
) -> None:
    """A later attempt must not spend quota analyzing successful document parts."""
    from app.services.requirement_extraction import (
        GeminiRequirementExtractor,
        RequirementExtractionError,
    )

    registration = await register(client, "checkpoint-retry")
    created = await client.post(
        "/api/v1/opportunities",
        headers=headers(registration),
        json={"title": "Detailed consultancy request"},
    )
    assert created.status_code == 201
    opportunity_id = created.json()["id"]
    response = await client.post(
        f"/api/v1/opportunities/{opportunity_id}/sources/text",
        headers=headers(registration),
        json={"text": "Mandatory audit qualification and relevant experience. " * 400},
    )
    assert response.status_code == 201

    calls = []
    attempts = [0]

    async def fake_extract(self, source, *, completed_chunks=None, on_chunk_completed=None):
        attempts[0] += 1
        calls.append(set((completed_chunks or {}).keys()))
        first = ExtractedOpportunity(summary="Previously verified evidence", roles=[])
        if attempts[0] == 1:
            assert on_chunk_completed is not None
            await on_chunk_completed(1, [first])
            await on_chunk_completed(2, [first])
            raise RequirementExtractionError("All AI providers unavailable")
        assert set(completed_chunks or {}) == {1, 2}
        if attempts[0] == 2:
            raise RequirementExtractionError("Provider unavailable before any new chunk")
        return ExtractedOpportunity(summary="Tender evaluated with resumed evidence", roles=[])

    with patch.object(GeminiRequirementExtractor, "extract", new=fake_extract):
        first_response = await client.post(
            f"/api/v1/opportunities/{opportunity_id}/analyze",
            headers=headers(registration),
        )
        assert first_response.status_code == 503
        second_response = await client.post(
            f"/api/v1/opportunities/{opportunity_id}/analyze",
            headers=headers(registration),
        )
        assert second_response.status_code == 503
        third_response = await client.post(
            f"/api/v1/opportunities/{opportunity_id}/analyze",
            headers=headers(registration),
        )
    assert third_response.status_code == 200, third_response.text
    assert calls == [set(), {1, 2}, {1, 2}]


async def test_analysis_retry_recovers_older_checkpoint_when_latest_was_lost(
    client: AsyncClient, session: AsyncSession,
) -> None:
    """A later attempt must not spend quota analyzing successful document parts."""
    from app.services.requirement_extraction import (
        GeminiRequirementExtractor,
        RequirementExtractionError,
    )

    registration = await register(client, "historical-checkpoint")
    created = await client.post(
        "/api/v1/opportunities",
        headers=headers(registration),
        json={"title": "Detailed consultancy request"},
    )
    assert created.status_code == 201
    opportunity_id = created.json()["id"]
    response = await client.post(
        f"/api/v1/opportunities/{opportunity_id}/sources/text",
        headers=headers(registration),
        json={"text": "Mandatory audit qualification and relevant experience. " * 400},
    )
    assert response.status_code == 201

    calls = []
    attempts = [0]

    async def fake_extract(self, source, *, completed_chunks=None, on_chunk_completed=None):
        attempts[0] += 1
        calls.append(set((completed_chunks or {}).keys()))
        first = ExtractedOpportunity(summary="Previously verified evidence", roles=[])
        if attempts[0] == 1:
            assert on_chunk_completed is not None
            await on_chunk_completed(1, [first])
            await on_chunk_completed(2, [first])
            raise RequirementExtractionError("All AI providers unavailable")
        assert set(completed_chunks or {}) == {1, 2}
        if attempts[0] == 2:
            raise RequirementExtractionError("Provider unavailable before any new chunk")
        return ExtractedOpportunity(summary="Tender evaluated with resumed evidence", roles=[])

    with patch.object(GeminiRequirementExtractor, "extract", new=fake_extract):
        first_response = await client.post(
            f"/api/v1/opportunities/{opportunity_id}/analyze",
            headers=headers(registration),
        )
        assert first_response.status_code == 503
        second_response = await client.post(
            f"/api/v1/opportunities/{opportunity_id}/analyze",
            headers=headers(registration),
        )
        assert second_response.status_code == 503
        # Simulate the historical defect: the latest failed attempt lost
        # its metadata even though an earlier failed version retained it.
        latest = await session.scalar(
            select(OpportunityAnalysis)
            .where(OpportunityAnalysis.opportunity_id == UUID(opportunity_id))
            .order_by(OpportunityAnalysis.version.desc())
        )
        assert latest is not None
        latest.extracted_metadata = {}
        await session.commit()
        third_response = await client.post(
            f"/api/v1/opportunities/{opportunity_id}/analyze",
            headers=headers(registration),
        )
    assert third_response.status_code == 200, third_response.text
    assert calls == [set(), {1, 2}, {1, 2}]


async def test_partial_requirements_match_available_roles_and_reuse_saved_source(
    client: AsyncClient, session: AsyncSession,
) -> None:
    registration = await register(client, "partial-role-review")
    person_id = await create_person_with_capabilities(client, registration)
    created = await client.post(
        "/api/v1/opportunities",
        headers=headers(registration),
        json={"title": "Engineering assignment"},
    )
    assert created.status_code == 201
    opportunity_id = created.json()["id"]
    base = f"/api/v1/opportunities/{opportunity_id}"
    response = await client.post(
        f"{base}/sources/text",
        headers=headers(registration),
        json={"text": "Senior Data Engineer with Python. A second specialist is also required."},
    )
    assert response.status_code == 201
    extracted = ExtractedOpportunity.model_validate(
        {
            "summary": "Two roles, one with missing qualifications.",
            "roles": [
                {
                    "title": "Senior Data Engineer",
                    "quantity": 1,
                    "requirements": [
                        {
                            "requirement_type": "skill",
                            "importance": "mandatory",
                            "label": "Python",
                            "normalized_value": "Python",
                            "weight": 3,
                        }
                    ],
                },
                {"title": "Second specialist", "quantity": 1, "requirements": []},
            ],
        }
    )
    with patch(
        "app.services.opportunities.GeminiRequirementExtractor.extract",
        new=AsyncMock(return_value=extracted),
    ):
        first = await client.post(f"{base}/analyze", headers=headers(registration))
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "needs_review"
    assert first.json()["readiness_score"] is None
    assert "Second specialist" in first.json()["error_message"]
    roles = (await client.get(f"{base}/roles", headers=headers(registration))).json()
    by_title = {role["title"]: role for role in roles}
    for title, expected_count in [("Senior Data Engineer", 1), ("Second specialist", 0)]:
        matches = await client.get(
            f"{base}/roles/{by_title[title]['id']}/matches", headers=headers(registration)
        )
        assert matches.status_code == 200
        assert len(matches.json()) == expected_count
        if expected_count:
            assert matches.json()[0]["person_id"] == person_id
            assert matches.json()[0]["mandatory_failed"] is False
    teams = await client.get(f"{base}/teams", headers=headers(registration))
    assert teams.status_code == 200
    assert teams.json() == []

    version = first.json()["version"]
    with patch(
        "app.services.opportunities.GeminiRequirementExtractor.extract",
        new=AsyncMock(side_effect=AssertionError("Saved matching must not re-extract the tender")),
    ):
        reused = await client.post(
            f"{base}/analyze?reuse_analysis_version={version}",
            headers=headers(registration),
        )
    assert reused.status_code == 200, reused.text
    assert reused.json()["status"] == "needs_review"
    assert reused.json()["version"] == version + 1
    assert reused.json()["readiness_score"] is None

    queued = await client.post(
        f"{base}/analyze/start?reuse_analysis_version={version + 1}",
        headers=headers(registration),
    )
    assert queued.status_code == 202, queued.text
    job = await session.get(AIJob, UUID(queued.json()["job_id"]))
    assert job is not None
    assert job.payload["reuse_analysis_version"] == version + 1

    changed = await client.post(
        f"{base}/sources/text",
        headers=headers(registration),
        json={"text": "Amended qualifications for the second specialist are now required."},
    )
    assert changed.status_code == 201
    rejected = await client.post(
        f"{base}/analyze/start?reuse_analysis_version={version + 1}",
        headers=headers(registration),
    )
    assert rejected.status_code == 409


async def test_credible_staffing_api_reports_vacancy_and_source_anchored_compliance(
    client: AsyncClient,
) -> None:
    registration = await register(client, "credible-vacancy")
    person_id = await create_person_with_capabilities(client, registration)
    opportunity = await client.post(
        "/api/v1/opportunities", headers=headers(registration),
        json={"title": "Data and legal assignment"},
    )
    base = "/api/v1/opportunities/" + opportunity.json()["id"]
    quote_a = "Data Engineer must have documented Python skills."
    quote_b = "Legal Specialist must hold a law degree."
    response = await client.post(
        base + "/sources/text", headers=headers(registration),
        json={"text": quote_a + "\n" + quote_b},
    )
    assert response.status_code == 201
    extracted = ExtractedOpportunity.model_validate({
        "summary": "Two distinct specialists.",
        "roles": [
            {"title": "Data Engineer", "requirements": [{
                "label": "Python skills", "requirement_type": "skill",
                "normalized_value": "Python", "source_excerpt": quote_a,
            }]},
            {"title": "Legal Specialist", "requirements": [{
                "label": "Bachelor's in Law", "requirement_type": "education",
                "minimum_degree_level": "bachelor", "normalized_value": "Law",
                "source_excerpt": quote_b,
            }]},
        ],
    })
    with patch(
        "app.services.opportunities.GeminiRequirementExtractor.extract",
        new=AsyncMock(return_value=extracted),
    ):
        analyzed = await client.post(base + "/analyze", headers=headers(registration))
    assert analyzed.status_code == 200, analyzed.text
    data = analyzed.json()
    assert data["readiness_score"] == 50
    assert data["analysis_diagnostics"]["readiness"]["filled_slots"] == 1
    assert not data["analysis_diagnostics"]["readiness"]["complete_team_found"]
    teams = await client.get(base + "/teams", headers=headers(registration))
    assert teams.status_code == 200, teams.text
    option = teams.json()[0]
    assert option["required_slots"] == 2
    assert len(option["members"]) == 1
    assert option["members"][0]["person_id"] == person_id
    assert option["members"][0]["staffing_status"] == "qualified"
    assert option["vacancies"][0]["role_title"] == "Legal Specialist"
    assert not option["mandatory_constraints_satisfied"]
    assert option["name"].startswith("Potential Team")
    roles = (await client.get(base + "/roles", headers=headers(registration))).json()
    legal_role = next(role for role in roles if role["title"] == "Legal Specialist")
    matches = await client.get(
        base + "/roles/" + legal_role["id"] + "/matches", headers=headers(registration),
    )
    assert matches.status_code == 200
    assert matches.json()[0]["staffing_status"] == "unsupported"
    assert matches.json()[0]["mandatory_findings"][0]["label"] == "Bachelor's in Law"


async def test_retry_resumes_extraction_and_completed_role(
    client: AsyncClient, session: AsyncSession,
) -> None:
    registration = await register(client, "durable-role-resume")
    await create_person_with_capabilities(client, registration)
    response = await client.post(
        "/api/v1/opportunities", headers=headers(registration),
        json={"title": "Data engineering assignment"},
    )
    assert response.status_code == 201
    opportunity_id = UUID(response.json()["id"])
    source = (
        "Senior Data Engineer must have Python. "
        "Database Specialist must have PostgreSQL."
    )
    response = await client.post(
        f"/api/v1/opportunities/{opportunity_id}/sources/text",
        headers=headers(registration), json={"text": source},
    )
    assert response.status_code == 201
    extracted = ExtractedOpportunity.model_validate({
        "summary": "Two consultants",
        "roles": [
            {
                "title": "Senior Data Engineer",
                "requirements": [{
                    "requirement_type": "skill", "label": "Python",
                    "normalized_value": "Python", "importance": "mandatory",
                    "source_excerpt": "Senior Data Engineer must have Python.",
                }],
            },
            {
                "title": "Database Specialist",
                "requirements": [{
                    "requirement_type": "skill", "label": "PostgreSQL",
                    "normalized_value": "PostgreSQL", "importance": "mandatory",
                    "source_excerpt": "Database Specialist must have PostgreSQL.",
                }],
            },
        ],
    })
    org = UUID(registration["organization_id"])
    user = UUID(registration["user_id"])
    job = uuid4()
    queued_at = datetime.now(UTC)
    service = OpportunityService(session, org, user)
    evaluate = service.matching.evaluate_batch
    calls = []

    def interrupt_after_one(*args, **kwargs):
        calls.append(args[2])
        if len(calls) == 2:
            raise RuntimeError("simulated restart during second role")
        return evaluate(*args, **kwargs)

    with (
        patch(
            "app.services.opportunities.GeminiRequirementExtractor.extract",
            new=AsyncMock(return_value=extracted),
        ) as extraction,
        patch.object(service.matching, "evaluate_batch", side_effect=interrupt_after_one),
        pytest.raises(RuntimeError, match="simulated restart"),
    ):
        await service.analyze(
            opportunity_id, resume_job_id=job, job_queued_at=queued_at,
        )
    assert extraction.await_count == 1
    assert len(calls) == 2
    prior = await service.repo.latest_analysis(opportunity_id)
    assert prior is not None and prior.status == AnalysisStatus.FAILED
    assert prior.extracted_metadata["_matching_checkpoint"]["roles"]

    retry = OpportunityService(session, org, user)
    with (
        patch(
            "app.services.opportunities.GeminiRequirementExtractor.extract",
            new=AsyncMock(side_effect=AssertionError("extraction repeated")),
        ) as extractor,
        patch.object(
            retry.matching, "evaluate_batch", wraps=retry.matching.evaluate_batch,
        ) as evaluation,
    ):
        result = await retry.analyze(
            opportunity_id, resume_interrupted=True, resume_job_id=job,
            job_queued_at=queued_at, job_attempt=2,
        )
    assert extractor.await_count == 0
    assert evaluation.call_count == 1
    assert result.status in {AnalysisStatus.COMPLETE, AnalysisStatus.NEEDS_REVIEW}
    diagnostics = result.analysis_diagnostics["performance"]
    assert diagnostics["attempts"] == 2
    assert diagnostics["extraction_reused"] is True
    assert sum(role["resumed"] for role in diagnostics["roles"]) == 1
    # A lease interruption after the final commit must not create a third version.
    same = await retry.analyze(
        opportunity_id, resume_interrupted=True, resume_job_id=job,
        job_queued_at=queued_at, job_attempt=3,
    )
    assert same.id == result.id
