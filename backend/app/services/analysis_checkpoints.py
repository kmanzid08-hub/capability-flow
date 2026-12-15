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
from typing import Any

from sqlalchemy import inspect

from app.models.opportunity import OpportunityAnalysis, OpportunityRequirement
from app.models.opportunity_enums import AnalysisStatus
from app.schemas.opportunity import ExtractedOpportunity
from app.services.matching import PersonProfile

CHECKPOINT_VERSION = 1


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
    digest = hashlib.sha256()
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
        CHECKPOINT_VERSION, title, candidate_limit,
        sorted(requirement_fingerprint(req) for req in requirements),
    ])


def checkpoint_data(previous: OpportunityAnalysis | None) -> dict[str, Any]:
    if previous is None or not isinstance(previous.extracted_metadata, dict):
        return {}
    result = previous.extracted_metadata.get("_matching_checkpoint")
    if isinstance(result, dict) and result.get("version") == CHECKPOINT_VERSION:
        return result
    return {}
