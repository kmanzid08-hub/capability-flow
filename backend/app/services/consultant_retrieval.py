"""Evidence-level hybrid retrieval for consultant shortlisting.

This never certifies qualification. Retrieval scores are used only to select
candidates for the existing deterministic, evidence-backed matching engine.
"""
import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any, cast

import httpx
from google import genai
from google.genai import types
from openai import AsyncOpenAI
from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.opportunity_config import get_opportunity_intelligence_settings
from app.services.matching import PersonProfile

logger = logging.getLogger(__name__)
_WORDS = re.compile(r"[a-z0-9]+")
_STOP = frozenset({
    "and", "the", "for", "with", "from", "this", "that", "must", "have",
    "years", "year", "experience", "required", "consultant", "expert",
    "qualification", "qualifications", "minimum", "role", "of", "in", "to",
    "a", "an", "on", "or", "at", "as", "by", "is",
})


@dataclass(frozen=True)
class EvidenceRecord:
    person_id: uuid.UUID
    evidence_type: str
    evidence_id: uuid.UUID
    content: str

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.content.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RetrievalHit:
    person_id: uuid.UUID
    score: float
    evidence_type: str
    evidence_id: uuid.UUID
    excerpt: str


def evidence_records(profile: PersonProfile) -> list[EvidenceRecord]:
    """Use approved structured CV evidence; never embed personal contact data."""
    person = profile.person
    entries: list[EvidenceRecord] = []

    def add(category: str, source: Any, *values: object) -> None:
        content = " | ".join(str(v).strip() for v in values if v is not None and str(v).strip())
        if content:
            entries.append(EvidenceRecord(person.id, category, source.id, content[:6000]))

    for skill in profile.skills:
        add("skill", skill, skill.name, skill.notes, skill.years_experience)
    for education in profile.education:
        add(
            "education", education, education.degree_level.value,
            education.degree_name, education.field_of_study,
        )
    for certification in profile.certifications:
        add(
            "certification", certification, certification.name,
            certification.issuer, certification.notes,
        )
    for employment in profile.employment:
        add(
            "employment", employment, employment.job_title, employment.industry,
            employment.description, employment.responsibilities,
            employment.achievements, employment.country,
        )
    for project in profile.projects:
        add(
            "project", project, project.project_name, project.role,
            project.sector, project.description, project.responsibilities,
            project.outcomes, project.skills_summary, project.country,
        )
    # Do not store raw CV text, phone numbers or emails in the vector index.
    return entries


def query_terms(query: str) -> set[str]:
    return {word for word in _WORDS.findall(query.lower()) if len(word) > 2 and word not in _STOP}


class ConsultantEvidenceRetriever:
    def __init__(self, session: AsyncSession, organization_id: uuid.UUID) -> None:
        self.session = session
        self.organization_id = organization_id

    async def refresh(self, profiles: list[PersonProfile]) -> int:
        """Sync changed evidence with bounded batches; never delete omitted profiles."""
        if not profiles:
            return 0
        selected = {profile.person.id for profile in profiles}
        existing_result = await self.session.execute(
            text(
                "SELECT person_id, evidence_type, evidence_id, content_hash "
                "FROM consultant_evidence_index WHERE organization_id=:org "
                "AND person_id IN :people"
            ).bindparams(bindparam("people", expanding=True)),
            {"org": self.organization_id, "people": list(selected)},
        )
        existing = {
            (row.person_id, row.evidence_type, row.evidence_id): row.content_hash
            for row in existing_result if row.person_id in selected
        }
        changed: list[dict[str, Any]] = []
        current: set[tuple[uuid.UUID, str, uuid.UUID]] = set()
        for profile in profiles:
            for record in evidence_records(profile):
                key = (record.person_id, record.evidence_type, record.evidence_id)
                current.add(key)
                if existing.get(key) != record.digest:
                    changed.append({
                        "org": self.organization_id, "person": record.person_id,
                        "kind": record.evidence_type, "evidence": record.evidence_id,
                        "content": record.content, "digest": record.digest,
                    })
        upsert = text(
            "INSERT INTO consultant_evidence_index "
            "(organization_id, person_id, evidence_type, evidence_id, content, "
            "content_hash, embedding_model, embedding) "
            "VALUES (:org, :person, :kind, :evidence, :content, :digest, NULL, NULL) "
            "ON CONFLICT (organization_id, person_id, evidence_type, evidence_id) "
            "DO UPDATE SET content=EXCLUDED.content, "
            "content_hash=EXCLUDED.content_hash, embedding=NULL, "
            "embedding_model=NULL, updated_at=now() "
            "WHERE consultant_evidence_index.content_hash IS DISTINCT FROM EXCLUDED.content_hash"
        )
        for offset in range(0, len(changed), 250):
            await self.session.execute(upsert, changed[offset:offset + 250])
        removed = [
            {"org": self.organization_id, "person": person, "kind": kind, "evidence": eid}
            for person, kind, eid in existing.keys() - current
        ]
        delete = text(
            "DELETE FROM consultant_evidence_index WHERE organization_id=:org "
            "AND person_id=:person AND evidence_type=:kind AND evidence_id=:evidence"
        )
        for offset in range(0, len(removed), 250):
            await self.session.execute(delete, removed[offset:offset + 250])
        return len(changed)

    async def coverage(self, model_id: str) -> dict[str, int]:
        result = await self.session.execute(
            text(
                "SELECT count(*) AS records, count(DISTINCT e.person_id) AS people, "
                "count(*) FILTER (WHERE e.embedding IS NOT NULL "
                "AND e.embedding_model=:model) AS embedded_records, "
                "count(DISTINCT e.person_id) FILTER (WHERE e.embedding IS NOT NULL "
                "AND e.embedding_model=:model) AS embedded_people "
                "FROM consultant_evidence_index e JOIN people p "
                "ON p.id=e.person_id AND p.organization_id=e.organization_id "
                "WHERE e.organization_id=:org AND p.profile_status != 'ARCHIVED'"
            ),
            {"org": self.organization_id, "model": model_id},
        )
        row = result.one()
        return {
            "records": int(row.records), "people": int(row.people),
            "embedded_records": int(row.embedded_records),
            "embedded_people": int(row.embedded_people),
        }

    @staticmethod
    async def _embeddings(
        texts: list[str],
        *,
        api_key: str,
        provider: str,
        model: str,
        task: str,
    ) -> list[list[float]]:
        if provider == "gemini":
            async with genai.Client(api_key=api_key).aio as client:
                config = types.EmbedContentConfig(
                    output_dimensionality=1536,
                    task_type=task,
                    **({"title": "Consultant evidence"} if task == "RETRIEVAL_DOCUMENT" else {}),
                )
                gemini_response = await client.models.embed_content(
                    model=model,
                    contents=cast(Any, texts),
                    config=config,
                )
            vectors = [item.values for item in (gemini_response.embeddings or [])]
        elif provider == "openai":
            openai_client = AsyncOpenAI(api_key=api_key, timeout=90.0, max_retries=1)
            openai_response = await openai_client.embeddings.create(
                model=model, input=texts, dimensions=1536,
            )
            vectors = [
                item.embedding for item in sorted(openai_response.data, key=lambda item: item.index)
            ]
        elif provider == "self_hosted":
            url = get_opportunity_intelligence_settings().rag_embedding_service_url
            if not url:
                raise ValueError("Missing self-hosted embedding service URL")
            async with httpx.AsyncClient(timeout=120.0) as client:
                response = await client.post(
                    url.rstrip("/") + "/embed",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={"model": model, "input": texts, "task": task},
                )
                response.raise_for_status()
                payload = response.json()
            if payload.get("model") != model:
                raise ValueError("Self-hosted embedding model mismatch")
            vectors = payload["embeddings"]
        else:
            raise ValueError("Unsupported RAG embedding provider")

        if len(vectors) != len(texts) or any(
            vector is None or len(vector) != 1536 for vector in vectors
        ):
            raise ValueError("Embedding provider returned an invalid vector count or dimension")
        return [list(vector) for vector in vectors if vector is not None]

    async def recycle_embeddings(self, model_id: str, *, limit: int = 500) -> int:
        """Reuse only exact text and model matches inside the same active tenant.

        No provider request is made. Content/hash guards protect concurrent edits.
        Source and destination must both belong to non-archived profiles.
        """
        rows = await self.session.execute(
            text(
                "WITH pending AS MATERIALIZED ("
                "SELECT e.person_id, e.evidence_type, e.evidence_id, e.content_hash, e.content "
                "FROM consultant_evidence_index e JOIN people p "
                "ON p.id=e.person_id AND p.organization_id=e.organization_id "
                "WHERE e.organization_id=:org AND p.profile_status != 'ARCHIVED' "
                "AND (e.embedding IS NULL OR e.embedding_model IS DISTINCT FROM :model)"
                "), existing AS MATERIALIZED ("
                "SELECT DISTINCT ON (s.content_hash, s.content) "
                "s.content_hash, s.content, s.embedding "
                "FROM consultant_evidence_index s JOIN people p "
                "ON p.id=s.person_id AND p.organization_id=s.organization_id "
                "WHERE s.organization_id=:org AND p.profile_status != 'ARCHIVED' "
                "AND s.embedding IS NOT NULL AND s.embedding_model=:model "
                "ORDER BY s.content_hash, s.content, s.person_id, s.evidence_id"
                "), reusable AS ("
                "SELECT pending.*, existing.embedding FROM pending JOIN existing "
                "ON pending.content_hash=existing.content_hash "
                "AND pending.content=existing.content "
                "ORDER BY pending.person_id, pending.evidence_id LIMIT :limit"
                ") UPDATE consultant_evidence_index e SET embedding=reusable.embedding, "
                "embedding_model=:model, updated_at=now() FROM reusable "
                "WHERE e.organization_id=:org AND e.person_id=reusable.person_id "
                "AND e.evidence_type=reusable.evidence_type AND e.evidence_id=reusable.evidence_id "
                "AND e.content_hash=reusable.content_hash AND e.content=reusable.content "
                "AND (e.embedding IS NULL OR e.embedding_model IS DISTINCT FROM :model) "
                "AND EXISTS (SELECT 1 FROM people p WHERE p.id=e.person_id "
                "AND p.organization_id=e.organization_id AND p.profile_status != 'ARCHIVED') "
                "RETURNING e.evidence_id"
            ), {"org": self.organization_id, "model": model_id, "limit": max(1, limit)},
        )
        count = len(list(rows))
        await self.session.commit()
        return count

    async def embed_missing(
        self,
        *,
        api_key: str,
        model: str = "gemini-embedding-001",
        provider: str = "gemini",
        batch_size: int = 8,
        max_batches: int = 2,
    ) -> int:
        """Bounded per-analysis backfill, with no charges unless shadow is enabled."""
        if max_batches <= 0:
            return 0
        model_id = f"{provider}:{model}"
        result = await self.session.execute(
            text(
                "WITH coverage AS ("
                "SELECT e.person_id, count(*) FILTER (WHERE e.embedding IS NOT NULL "
                "AND e.embedding_model=:model) AS done "
                "FROM consultant_evidence_index e "
                "WHERE e.organization_id=:org GROUP BY e.person_id"
                "), pending AS ("
                "SELECT e.person_id, e.evidence_type, e.evidence_id, e.content, e.content_hash, "
                "coverage.done, row_number() OVER (PARTITION BY e.person_id "
                "ORDER BY e.evidence_type, e.evidence_id) AS pending_rank "
                "FROM consultant_evidence_index e JOIN people p "
                "ON p.id=e.person_id AND p.organization_id=e.organization_id "
                "JOIN coverage ON coverage.person_id=e.person_id "
                "WHERE e.organization_id=:org AND p.profile_status != 'ARCHIVED' "
                "AND (e.embedding IS NULL OR e.embedding_model IS DISTINCT FROM :model)"
                ") SELECT person_id, evidence_type, evidence_id, content, content_hash "
                "FROM pending ORDER BY done + pending_rank, person_id, evidence_id "
                "LIMIT :limit"
            ),
            {
                "org": self.organization_id,
                "model": model_id,
                "limit": batch_size * max_batches,
            },
        )
        rows = list(result)
        await self.session.commit()
        completed = 0
        for offset in range(0, len(rows), batch_size):
            batch = rows[offset : offset + batch_size]
            # Identical content in a batch needs one provider vector, not one
            # provider request per evidence row. Keep individual evidence identities.
            unique = list(dict.fromkeys(item.content for item in batch))
            vectors = await self._embeddings(
                unique, api_key=api_key, provider=provider, model=model,
                task="RETRIEVAL_DOCUMENT",
            )
            by_content = dict(zip(unique, vectors, strict=True))
            updates = [
                {
                    "person": str(item.person_id), "kind": item.evidence_type,
                    "evidence": str(item.evidence_id), "digest": item.content_hash,
                    "content": item.content,
                    "vector": "[" + ",".join(str(v) for v in by_content[item.content]) + "]",
                }
                for item in batch
            ]
            updated = await self.session.execute(
                text(
                    "UPDATE consultant_evidence_index e "
                    "SET embedding=CAST(u.vector AS vector), embedding_model=:model, "
                    "updated_at=now() FROM jsonb_to_recordset(CAST(:updates AS jsonb)) "
                    "AS u(person uuid, kind text, evidence uuid, digest text, content text, "
                    "vector text) WHERE e.organization_id=:org AND e.person_id=u.person "
                    "AND e.evidence_type=u.kind AND e.evidence_id=u.evidence "
                    "AND e.content_hash=u.digest AND e.content=u.content "
                    "AND EXISTS (SELECT 1 FROM people p WHERE p.id=e.person_id "
                    "AND p.organization_id=e.organization_id AND p.profile_status != 'ARCHIVED') "
                    "AND (e.embedding IS NULL OR e.embedding_model IS DISTINCT FROM :model) "
                    "RETURNING e.evidence_id"
                ), {"org": self.organization_id, "model": model_id,
                    "updates": json.dumps(updates)},
            )
            completed += len(list(updated))
            await self.session.commit()
        return completed

    @staticmethod
    async def embed_query(
        query: str,
        *,
        api_key: str,
        model: str = "gemini-embedding-001",
        provider: str = "gemini",
    ) -> list[float]:
        vectors = await ConsultantEvidenceRetriever._embeddings(
            [query[:8000]],
            api_key=api_key,
            provider=provider,
            model=model,
            task="RETRIEVAL_QUERY",
        )
        return vectors[0]

    async def retrieve_comparison(
        self,
        query: str,
        *,
        limit: int = 100,
        query_embedding: list[float] | None = None,
        embedding_model: str | None = None,
        embedded_fraction: float = 1.0,
    ) -> tuple[list[RetrievalHit], list[RetrievalHit], list[RetrievalHit]]:
        """Compute lexical and semantic person rankings from one scoped scan.

        Fuse ranks instead of adding incompatible raw text and vector scores.
        The semantic weight grows with measured evidence coverage; a missing
        embedding is not evidence of a missing qualification.
        """
        limit = max(1, min(limit, 500))
        if query_embedding is not None and len(query_embedding) != 1536:
            raise ValueError("Expected 1536-dimensional query embedding")
        lexical_query = " | ".join(sorted(query_terms(query))[:60])
        if not lexical_query and query_embedding is None:
            return [], [], []
        parameters: dict[str, Any] = {
            "org": self.organization_id, "query": lexical_query, "limit": limit,
        }
        lex = (
            "ts_rank_cd(to_tsvector('simple', e.content), to_tsquery('simple', :query))"
            if lexical_query else "0.0"
        )
        semantic = "0.0"
        if query_embedding is not None:
            parameters["embedding"] = (
                "[" + ",".join(f"{float(v):.8f}" for v in query_embedding) + "]"
            )
            model_filter = ""
            if embedding_model is not None:
                parameters["embedding_model"] = embedding_model
                model_filter = "OR e.embedding_model IS DISTINCT FROM :embedding_model "
            semantic = (
                "CASE WHEN e.embedding IS NULL " + model_filter
                + "THEN 0.0 ELSE GREATEST(0.0, "
                "1.0 - (e.embedding <=> CAST(:embedding AS vector))) END"
            )
        statement = text(
            "WITH scored AS MATERIALIZED ("
            "SELECT e.person_id, e.evidence_type, e.evidence_id, e.content, "
            + lex + " AS lex, " + semantic + " AS sem "
            "FROM consultant_evidence_index e JOIN people p "
            "ON p.id=e.person_id AND p.organization_id=e.organization_id "
            "WHERE e.organization_id=:org AND p.profile_status != 'ARCHIVED'"
            "), lexical AS ("
            "SELECT DISTINCT ON (person_id) person_id, evidence_type, evidence_id, content, "
            "lex AS score FROM scored WHERE lex > 0 "
            "ORDER BY person_id, lex DESC, evidence_id"
            "), semantic AS ("
            "SELECT DISTINCT ON (person_id) person_id, evidence_type, evidence_id, content, "
            "sem AS score FROM scored WHERE sem > 0 "
            "ORDER BY person_id, sem DESC, evidence_id"
            ") SELECT 'lexical' AS mode, * FROM ("
            "SELECT * FROM lexical ORDER BY score DESC, person_id LIMIT :limit"
            ") l UNION ALL SELECT 'semantic' AS mode, * FROM ("
            "SELECT * FROM semantic ORDER BY score DESC, person_id LIMIT :limit"
            ") s"
        )
        rows = await self.session.execute(statement, parameters)
        lexical: list[RetrievalHit] = []
        semantic_hits: list[RetrievalHit] = []
        for row in rows:
            hit = RetrievalHit(
                row.person_id, float(row.score), row.evidence_type,
                row.evidence_id, row.content[:450],
            )
            (lexical if row.mode == "lexical" else semantic_hits).append(hit)
        lexical.sort(key=lambda hit: (-hit.score, str(hit.person_id)))
        semantic_hits.sort(key=lambda hit: (-hit.score, str(hit.person_id)))
        hybrid = fuse_rankings(
            lexical, semantic_hits, limit=limit, embedded_fraction=embedded_fraction,
        )
        return lexical, hybrid, semantic_hits

    async def retrieve(
        self,
        query: str,
        *,
        limit: int = 100,
        query_embedding: list[float] | None = None,
        embedding_model: str | None = None,
    ) -> list[RetrievalHit]:
        _, hybrid, _ = await self.retrieve_comparison(
            query, limit=limit, query_embedding=query_embedding,
            embedding_model=embedding_model,
        )
        return hybrid


def fuse_rankings(
    lexical: list[RetrievalHit],
    semantic: list[RetrievalHit],
    *,
    limit: int,
    embedded_fraction: float,
    max_semantic_weight: float = 0.5,
) -> list[RetrievalHit]:
    """Coverage-aware reciprocal rank fusion. Keep lexical as the sparse prior."""
    if max_semantic_weight <= 0 or not semantic:
        return lexical[:limit]
    if not lexical:
        return semantic[:limit]
    semantic_weight = min(1.0, max(0.0, embedded_fraction)) * min(
        0.5, max(0.0, max_semantic_weight),
    )
    if semantic_weight == 0:
        return lexical[:limit]
    scores: dict[uuid.UUID, float] = {}
    evidence: dict[uuid.UUID, RetrievalHit] = {}
    for hits, weight in ((lexical, 1.0 - semantic_weight), (semantic, semantic_weight)):
        for rank, hit in enumerate(hits, start=1):
            scores[hit.person_id] = scores.get(hit.person_id, 0.0) + weight / (60 + rank)
            evidence.setdefault(hit.person_id, hit)
    ordered = sorted(scores, key=lambda person: (-scores[person], str(person)))
    return [
        RetrievalHit(person, scores[person], evidence[person].evidence_type,
                     evidence[person].evidence_id, evidence[person].excerpt)
        for person in ordered[:limit]
    ]


def summarize_shadow_recall(
    baseline: list[uuid.UUID], retrieved: set[uuid.UUID]
) -> tuple[int, int]:
    """Count baseline top candidates retained by retrieval without altering rankings."""
    return sum(person_id in retrieved for person_id in baseline), len(baseline)


def shortlist_metrics(
    baseline: list[uuid.UUID],
    lexical: list[uuid.UUID],
    hybrid: list[uuid.UUID],
    *,
    eligible: set[uuid.UUID],
    cutoffs: tuple[int, ...] = (10, 25, 50),
) -> list[dict[str, int]]:
    """Compare fixed shortlist budgets, using deterministic labels only.

    Eligible recall is not externally validated qualification accuracy.
    Empty eligible denominators remain explicit (no invented 100%).
    """
    rows = []
    baseline_set = set(baseline)
    for limit in cutoffs:
        lex = set(lexical[:limit])
        hyb = set(hybrid[:limit])
        rows.append({
            "limit": limit,
            "baseline": len(baseline_set),
            "lexical_retained": len(baseline_set & lex),
            "hybrid_retained": len(baseline_set & hyb),
            "eligible": len(eligible),
            "lexical_eligible": len(eligible & lex),
            "hybrid_eligible": len(eligible & hyb),
        })
    return rows


def labeled_retrieval_metrics(
    retrieved: list[uuid.UUID], labels: dict[uuid.UUID, bool], limit: int,
) -> dict[str, int]:
    """Evaluate independently reviewed labels, excluding unjudged hits.

    Reports counts instead of pretending unlabeled people are negative examples.
    """
    shortlist = set(retrieved[:max(limit, 0)])
    judged = shortlist & labels.keys()
    relevant = {person for person, qualified in labels.items() if qualified}
    return {
        "retrieved": len(shortlist),
        "judged_retrieved": len(judged),
        "relevant_retrieved": len(shortlist & relevant),
        "total_judged": len(labels),
        "total_relevant": len(relevant),
    }
