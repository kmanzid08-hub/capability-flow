"""PostgreSQL + pgvector acceptance tests against a disposable migrated database."""
import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.opportunity_config import OpportunityIntelligenceSettings
from app.models.capability import PersonSkill
from app.services.consultant_retrieval import ConsultantEvidenceRetriever
from app.workers.embedding_backfill import synchronize_evidence_once


@pytest.mark.asyncio
async def test_tenant_isolation_person_level_retrieval_and_vector_similarity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = os.getenv("RAG_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Requires disposable RAG_TEST_DATABASE_URL")
    engine = create_async_engine(database_url)
    org_one, org_two, user = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    first, second, different_tenant, archived = (uuid.uuid4() for _ in range(4))
    vec = "[" + ",".join(["1.0"] + ["0.0"] * 1535) + "]"
    try:
        async with AsyncSession(engine) as session:
            await session.execute(
                text(
                    "INSERT INTO organizations(id, name, slug, status) "
                    "VALUES (:a, 'First', :slug_a, 'ACTIVE'), "
                    "(:b, 'Second', :slug_b, 'ACTIVE')"
                ),
                {"a": org_one, "b": org_two,
                 "slug_a": f"rag-test-{org_one}", "slug_b": f"rag-test-{org_two}"},
            )
            await session.execute(
                text(
                    "INSERT INTO users (id,email,password_hash,full_name,is_active) "
                    "VALUES (:id, :email, 'unused', 'RAG test', true)"
                ),
                {"id": user, "email": f"rag-{user}@example.invalid"},
            )
            for person, org, status in (
                (first, org_one, "ACTIVE"),
                (second, org_one, "ACTIVE"),
                (different_tenant, org_two, "ACTIVE"),
                (archived, org_one, "ARCHIVED"),
            ):
                await session.execute(
                    text(
                        "INSERT INTO people (id, organization_id, first_name, "
                        "last_name, display_name, availability_status, "
                        "profile_status, created_by_user_id, updated_by_user_id) "
                        "VALUES (:id, :org, 'Sample', 'Consultant', 'Sample Consultant', "
                        "'UNKNOWN', :status, :user, :user)"
                    ),
                    {"id": person, "org": org, "status": status, "user": user},
                )
            for person, org, count in (
                (first, org_one, 8),
                (second, org_one, 1),
                (different_tenant, org_two, 1),
                (archived, org_one, 1),
            ):
                for i in range(count):
                    await session.execute(
                        text(
                            "INSERT INTO consultant_evidence_index "
                            "(organization_id, person_id, evidence_type, evidence_id, "
                            "content, content_hash, embedding_model, embedding) "
                            "VALUES (:org, :person, 'project', :eid, :content, "
                            "'test', :model, CAST(:vector AS vector))"
                        ),
                        {
                            "org": org, "person": person,
                            "eid": uuid.UUID(int=(person.int & ~255) + i),
                            "content": "soil testing laboratory" if i == 0 else "unrelated",
                            "model": "test" if i == 0 else None,
                            "vector": vec if i == 0 else None,
                        },
                    )
            await session.commit()
            retriever = ConsultantEvidenceRetriever(session, org_one)
            hits = await retriever.retrieve("soil testing", limit=5)
            assert {hit.person_id for hit in hits} == {first, second}
            assert len(hits) == 2
            vector_hits = await retriever.retrieve(
                "soil testing", limit=5, query_embedding=[1.0] + [0.0] * 1535
            )
            assert {hit.person_id for hit in vector_hits} == {first, second}
            await session.rollback()
            # Org isolation and archived exclusion must also hold on the pure
            # semantic path, with no lexical terms.
            semantic_hits = await retriever.retrieve(
                "", limit=5, query_embedding=[1.0] + [0.0] * 1535
            )
            assert {hit.person_id for hit in semantic_hits} == {first, second}
            await session.rollback()

            sent: list[str] = []

            async def fake_embeddings(texts: list[str], **_kwargs: object) -> list[list[float]]:
                sent.extend(texts)
                return [[1.0] + [0.0] * 1535 for _ in texts]

            monkeypatch.setattr(
                ConsultantEvidenceRetriever, "_embeddings", staticmethod(fake_embeddings),
            )
            # One batch touches both people, rather than fully processing the
            # first person's eight records before the second person's record.
            updated = await retriever.embed_missing(
                api_key="mock", model="fair-test", batch_size=2, max_batches=1,
            )
            assert updated == 2
            assert sent == ["soil testing laboratory"]
            coverage = await retriever.coverage("gemini:fair-test")
            assert coverage == {
                "records": 9, "people": 2, "embedded_records": 2, "embedded_people": 2,
            }
            await session.rollback()
            updated = await retriever.embed_missing(
                api_key="mock", model="fair-test", batch_size=2, max_batches=1,
            )
            assert updated == 2
            assert (await retriever.coverage("gemini:fair-test"))["embedded_records"] == 4
            assert sent == ["soil testing laboratory", "unrelated"]
            # Existing exact same-model text can finish the remaining records
            # without another provider call. No cross-tenant reuse.
            reused = await retriever.recycle_embeddings("gemini:fair-test")
            assert reused == 5
            assert (await retriever.coverage("gemini:fair-test"))["embedded_records"] == 9
            assert sent == ["soil testing laboratory", "unrelated"]
            await session.rollback()
            assert (await ConsultantEvidenceRetriever(
                session, org_two,
            ).coverage("gemini:fair-test"))["embedded_records"] == 0
            assert await ConsultantEvidenceRetriever(
                session, org_two,
            ).recycle_embeddings("gemini:fair-test") == 0

            # Regression: production uses a revision-pinned identifier longer than
            # the original VARCHAR(100). Persist it exactly, never truncate or
            # recycle vectors from a different model.
            pinned_model = (
                "minishlab/blink-multilingual-64M-int8@"
                "6221f95907a4522e78e9e7663ec65bf86edcffa7:model2vec-0.13.0-v1"
            )
            model_id = f"self_hosted:{pinned_model}"
            assert len(model_id) > 100
            assert await retriever.recycle_embeddings(model_id) == 0
            assert await retriever.embed_missing(
                api_key="mock", provider="self_hosted", model=pinned_model,
                batch_size=2, max_batches=1,
            ) == 2
            assert (await retriever.coverage(model_id))["embedded_records"] == 2
            assert (await retriever.coverage("gemini:fair-test"))["embedded_records"] == 7
            await session.rollback()
            assert await retriever.embed_missing(
                api_key="mock", provider="self_hosted", model=pinned_model,
                batch_size=2, max_batches=1,
            ) == 2
            assert await retriever.recycle_embeddings(model_id) == 5
            assert (await retriever.coverage(model_id))["embedded_records"] == 9
            assert (await retriever.coverage("gemini:fair-test"))["embedded_records"] == 0
            stored_model = await session.scalar(text(
                "SELECT embedding_model FROM consultant_evidence_index "
                "WHERE organization_id=:org AND embedding_model=:model LIMIT 1"
            ), {"org": org_one, "model": model_id})
            assert stored_model == model_id
            await session.rollback()

            # An active profile that has never had an opportunity analysis
            # must be discovered by independent synchronization.
            await session.execute(text(
                "DELETE FROM consultant_evidence_index WHERE organization_id=:org"
            ), {"org": org_two})
            session.add(PersonSkill(
                organization_id=org_two, person_id=different_tenant, name="New skill",
            ))
            session.add(PersonSkill(
                organization_id=org_one, person_id=archived, name="Archived skill",
            ))
            await session.commit()
            monkeypatch.setattr(
                "app.workers.embedding_backfill.AsyncSessionLocal",
                async_sessionmaker(engine, expire_on_commit=False),
            )
            changed, _ = await synchronize_evidence_once(
                OpportunityIntelligenceSettings(
                    rag_shadow_enabled=True, rag_embedding_model="fair-test",
                )
            )
            assert changed >= 1
            coverage = await ConsultantEvidenceRetriever(session, org_two).coverage(
                "gemini:fair-test"
            )
            assert coverage == {
                "records": 1, "people": 1, "embedded_records": 0, "embedded_people": 0,
            }
            archived_skill_count = await session.scalar(text(
                "SELECT count(*) FROM consultant_evidence_index WHERE organization_id=:org "
                "AND person_id=:person AND evidence_type='skill'"
            ), {"org": org_one, "person": archived})
            assert archived_skill_count == 0
    finally:
        await engine.dispose()
