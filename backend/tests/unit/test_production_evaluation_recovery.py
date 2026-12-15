"""Regressions for the December 15 production evaluation failures."""
from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest

from app.models.opportunity_enums import AnalysisStatus, MatchStatus, RequirementImportance
from app.schemas.opportunity import ExtractedOpportunity
from app.services.analysis_checkpoints import completed_extraction
from app.services.consultant_retrieval import RetrievalHit, fuse_rankings
from app.services.evidence_change_signal import (
    _forget_rolled_back_change,
    _notify_committed_change,
    register_sync_wakeup,
    unregister_sync_wakeup,
)
from app.services.matching import MatchingEngine, RequirementEvaluation
from app.services.requirement_deduplication import linked_proof_groups

SOURCE = (
    "Experience of rendering agribusiness corporate strategic plan services "
    "demonstrated by two certificates of rendered services from competent authorities."
)


def test_completed_extraction_reused_only_for_same_job_and_source() -> None:
    job = uuid.uuid4()
    extracted = ExtractedOpportunity.model_validate({"summary": "Tender", "roles": []})
    prior = SimpleNamespace(
        status=AnalysisStatus.FAILED, source_snapshot=SOURCE,
        extracted_metadata={**extracted.model_dump(mode="json"), "_resume_job_id": str(job)},
    )
    assert completed_extraction(prior, SOURCE, job) == extracted
    assert completed_extraction(prior, "Changed source", job) is None
    assert completed_extraction(prior, SOURCE, uuid.uuid4()) is None
    prior.extracted_metadata["_chunk_checkpoint"] = {}
    assert completed_extraction(prior, SOURCE, job) is None


def test_linked_certificate_proof_preserves_mandatory_gate_without_double_weight() -> None:
    exp_id, doc_id, other_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    def req(rid, kind, label, count=None, excerpt=SOURCE):
        return SimpleNamespace(
            id=rid, requirement_type=kind, importance=RequirementImportance.MANDATORY,
            label=label, minimum_count=count, source_excerpt=excerpt, normalized_value=None,
            values_json=None, weight=1.0,
        )

    experience = req(exp_id, "experience", "Agribusiness strategy experience")
    proof = req(doc_id, "document", "Two certificates of rendered services", 2)
    other = req(other_id, "skill", "Financial modelling", excerpt="Financial modelling")
    groups = linked_proof_groups([experience, proof, other], SOURCE + " Financial modelling")
    assert groups == {exp_id: exp_id, doc_id: exp_id}
    assert linked_proof_groups([experience, proof], "Unrelated source") == {}
    assert linked_proof_groups(
        [experience, proof, req(uuid.uuid4(), "document", "Three certificates", 3)],
        SOURCE,
    ) == {}

    engine = object.__new__(MatchingEngine)
    engine.evaluate_requirement = lambda profile, requirement: RequirementEvaluation(
        status=MatchStatus.MATCHED if requirement.id == other_id else MatchStatus.MISSING,
        score=1.0 if requirement.id == other_id else 0.0,
        evidence=[], explanation="test",
    )
    profile = SimpleNamespace(person=SimpleNamespace(id=uuid.uuid4()))
    grouped = engine.evaluate(profile, [experience, proof, other], proof_groups=groups)
    ungrouped = engine.evaluate(profile, [experience, proof, other])
    assert grouped.mandatory_failed and ungrouped.mandatory_failed
    assert grouped.mandatory_pass_rate == 0.5
    assert ungrouped.mandatory_pass_rate == pytest.approx(1 / 3, abs=0.0001)
    assert len(grouped.requirement_results) == 3


@pytest.mark.asyncio
async def test_evidence_wakeup_after_commit_not_rollback() -> None:
    wakeup = asyncio.Event()
    register_sync_wakeup(wakeup)
    try:
        session = SimpleNamespace(info={"_consultant_evidence_changed": True})
        _forget_rolled_back_change(session)
        _notify_committed_change(session)
        await asyncio.sleep(0)
        assert not wakeup.is_set()
        session.info["_consultant_evidence_changed"] = True
        _notify_committed_change(session)
        await asyncio.wait_for(wakeup.wait(), timeout=1)
    finally:
        unregister_sync_wakeup(wakeup)


def test_zero_semantic_weight_is_lexical_control() -> None:
    hit = RetrievalHit(uuid.uuid4(), 0.8, "project", uuid.uuid4(), "Evidence")
    assert fuse_rankings(
        [], [hit], limit=10, embedded_fraction=1, max_semantic_weight=0,
    ) == []
    assert fuse_rankings(
        [], [hit], limit=10, embedded_fraction=1, max_semantic_weight=0.25,
    ) == [hit]
