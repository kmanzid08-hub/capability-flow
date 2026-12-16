"""Bounded, tenant-scoped retry checkpoints for tender analysis.

Checkpoints are valid only for the same durable job and source. Candidate
checkpoints additionally require an exact profile and requirement fingerprint.
A checkpoint never changes the matching rules or asserts additional evidence.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from datetime import date
from typing import Any

from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.opportunity import (
    CandidateMatch,
    OpportunityAnalysis,
    OpportunityRequirement,
    OpportunityRole,
    RequirementMatch,
)
from app.models.opportunity_enums import AnalysisStatus
from app.schemas.opportunity import ExtractedOpportunity
from app.services.matching import (
    CandidateEvaluation,
    Evidence,
    PersonProfile,
    RequirementEvaluation,
)

CHECKPOINT_VERSION = 2


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()
    ).hexdigest()


def completed_extraction(
    previous: OpportunityAnalysis | None, source: str, job_id: uuid.UUID | None,
) -> ExtractedOpportunity | None:
    if (
        previous is None or job_id is None
        or previous.status != AnalysisStatus.FAILED
        or previous.source_snapshot != source
        or not isinstance(previous.extracted_metadata, dict)
        or previous.extracted_metadata.get("_resume_job_id") != str(job_id)
        or "_chunk_checkpoint" in previous.extracted_metadata
    ):
        return None
    try:
        return ExtractedOpportunity.model_validate(previous.extracted_metadata)
    except ValueError:
        return None


def profile_fingerprint(profiles: Sequence[PersonProfile]) -> str:
    """Hash loaded structured records, not just row counts or timestamps.

    A changed field, deleted record, archive, or newly added person invalidates
    all role checkpoints. Only a digest is stored; no extra CV copies.
    """
    digest = hashlib.sha256(date.today().isoformat().encode())
    for profile in sorted(profiles, key=lambda p: str(p.person.id)):
        records = (
            [profile.person], profile.skills, profile.education,
            profile.certifications, profile.employment, profile.projects,
            profile.documents,
        )
        for group in records:
            for record in sorted(group, key=lambda item: str(item.id)):
                mapper = inspect(type(record))
                digest.update(_digest({
                    "table": mapper.local_table.name,
                    **{key.key: getattr(record, key.key) for key in mapper.column_attrs},
                }).encode())
    return digest.hexdigest()


def requirement_fingerprint(req: OpportunityRequirement) -> str:
    fields = (
        "requirement_type", "importance", "label", "normalized_value", "values_json",
        "minimum_years", "minimum_count", "minimum_degree_level", "operator",
        "weight", "evidence_required", "notes", "source_excerpt",
    )
    return _digest({key: getattr(req, key) for key in fields})


def role_fingerprint(
    title: str, requirements: Sequence[OpportunityRequirement], candidate_limit: int,
) -> str:
    return _digest([
        CHECKPOINT_VERSION, "credential-selection-v2", title, candidate_limit,
        sorted(requirement_fingerprint(req) for req in requirements),
    ])


def checkpoint_data(previous: OpportunityAnalysis | None) -> dict[str, Any]:
    if previous is None or not isinstance(previous.extracted_metadata, dict):
        return {}
    result = previous.extracted_metadata.get("_matching_checkpoint")
    if isinstance(result, dict) and result.get("version") == CHECKPOINT_VERSION:
        return result
    return {}


def candidate_facts(evaluations: Sequence[CandidateEvaluation]) -> dict[str, dict[str, Any]]:
    """The remaining requirement evidence already lives in requirement_matches."""
    return {
        str(item.person.id): {
            "mandatory_unverified": item.mandatory_unverified,
            "role_relevance_score": item.role_relevance_score,
            "comparable_assignment_count": item.comparable_assignment_count,
            "supporting_requirement_count": item.supporting_requirement_count,
            "domain_evidence_required": item.domain_evidence_required,
            "domain_evidence_count": item.domain_evidence_count,
        }
        for item in evaluations
    }


async def restore_role(
    session: AsyncSession, organization_id: uuid.UUID, opportunity_id: uuid.UUID,
    checkpoint: dict[str, Any], profile_hash: str, role: OpportunityRole,
    requirements: Sequence[OpportunityRequirement], profiles: Sequence[PersonProfile],
    candidate_limit: int,
) -> list[CandidateEvaluation] | None:
    """Rehydrate completed role results only if every stored input still matches."""
    if checkpoint.get("profiles") != profile_hash:
        return None
    roles = checkpoint.get("roles", {})
    saved = roles.get(str(role.sort_order)) if isinstance(roles, dict) else None
    if not isinstance(saved, dict) or saved.get("signature") != role_fingerprint(
        role.title, requirements, candidate_limit,
    ):
        return None
    try:
        old_role_id = uuid.UUID(saved["role_id"])
        facts = saved["candidates"]
        if not isinstance(facts, dict):
            return None
    except (ValueError, TypeError, KeyError):
        return None
    old_requirements = list(await session.scalars(
        select(OpportunityRequirement).where(
            OpportunityRequirement.role_id == old_role_id,
            OpportunityRequirement.organization_id == organization_id,
            OpportunityRequirement.opportunity_id == opportunity_id,
        )
    ))
    new_by_key = {requirement_fingerprint(req): req.id for req in requirements}
    old_to_new = {
        req.id: new_by_key.get(requirement_fingerprint(req)) for req in old_requirements
    }
    if (
        len(new_by_key) != len(requirements)
        or len(old_requirements) != len(requirements)
        or None in old_to_new.values()
        or len(set(old_to_new.values())) != len(requirements)
    ):
        return None
    matches = list(await session.scalars(
        select(CandidateMatch).where(
            CandidateMatch.role_id == old_role_id,
            CandidateMatch.organization_id == organization_id,
            CandidateMatch.opportunity_id == opportunity_id,
        ).order_by(CandidateMatch.rank)
    ))
    people = {profile.person.id: profile.person for profile in profiles}
    if (
        len(matches) != len(facts) or len(matches) > candidate_limit
        or any(m.person_id not in people or str(m.person_id) not in facts for m in matches)
    ):
        return None
    if not matches:
        return [] if not people else None
    rows = await session.scalars(
        select(RequirementMatch).where(
            RequirementMatch.organization_id == organization_id,
            RequirementMatch.candidate_match_id.in_([m.id for m in matches]),
        )
    )
    result_by_match: dict[uuid.UUID, dict[uuid.UUID, RequirementEvaluation]] = {}
    try:
        for row in rows:
            new_id = old_to_new.get(row.requirement_id)
            if new_id is None:
                return None
            evidence = row.evidence_json or []
            results = result_by_match.setdefault(row.candidate_match_id, {})
            if new_id in results:
                return None
            results[new_id] = RequirementEvaluation(
                status=row.status, score=row.score,
                evidence=[
                    Evidence(str(item["source"]), str(item["label"]),
                             str(item["detail"]) if item.get("detail") is not None else None)
                    for item in evidence
                ],
                explanation=row.explanation or "",
                relevant_unverified_evidence=any(
                    item.get("supports_requirement") is True for item in evidence
                ),
            )
        restored = []
        for match in matches:
            results = result_by_match.get(match.id, {})
            if set(results) != set(new_by_key.values()):
                return None
            restored.append(CandidateEvaluation(
                person=people[match.person_id], score=match.score,
                mandatory_pass_rate=match.mandatory_pass_rate,
                preferred_pass_rate=match.preferred_pass_rate,
                mandatory_failed=match.mandatory_failed,
                requirement_results=results, **facts[str(match.person_id)],
            ))
        return restored
    except (KeyError, TypeError, ValueError):
        return None
