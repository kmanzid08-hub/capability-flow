"""Conservative, source-anchored duplicate requirement reconciliation.

Do not turn a set of alternatives into multiple mandatory gates or sum the
weights of duplicate extractions. Ambiguous and independently scored criteria
are kept, not guessed away.
"""
from __future__ import annotations

import re
import uuid
from collections.abc import Sequence

from app.models.opportunity import OpportunityRequirement
from app.models.opportunity_enums import RequirementImportance, RequirementType
from app.schemas.opportunity import ExtractedOpportunity, RequirementDraft, RoleDraft
from app.services.evidence_reasoning import documentary_proof_subject
from app.services.matching_semantics import meaningful_tokens
from app.services.requirement_normalization import (
    normalize_requirement_fields,
    normalize_requirement_minimum_count,
    normalize_requirement_type,
)
from app.services.source_grounding import source_key

_SCORED = re.compile(r"\b\d+(?:\.\d+)?\s*(?:points?|marks?|pts?)(?:\b|$)", re.I)
_DEGREE_WORD = re.compile(
    r"\b(?:master(?:s|'s)?|msc|mba|bachelor(?:s|'s)?|bsc|doctorate|phd|diploma)\b",
    re.I,
)
_CERTIFICATE_WORD = re.compile(r"\b(?:certificates?|reference letters?)\b", re.I)


def _anchored(req: RequirementDraft, source: str) -> str:
    quote = source_key(req.source_excerpt or "")
    return quote if len(quote) >= 12 and f" {quote} " in source else ""


def _targets(req: RequirementDraft) -> tuple[frozenset[str], str]:
    value, values, operator = normalize_requirement_fields(req)
    return (
        frozenset(source_key(item) for item in ([value] if value else []) + (values or [])),
        operator,
    )


def _same_clause(a: str, b: str) -> bool:
    return bool(a and b and (f" {a} " in f" {b} " or f" {b} " in f" {a} "))


def _single_preferred_degree(quote: str) -> bool:
    return (
        bool(re.search(r"\b(?:should|would) ideally\b", quote))
        and len(_DEGREE_WORD.findall(quote)) == 1
        and not re.search(r"\b(?:must|shall|mandatory|compulsory)\b", quote)
    )


def _duplicate(a: RequirementDraft, b: RequirementDraft, source: str) -> bool:
    qa, qb = _anchored(a, source), _anchored(b, source)
    if not _same_clause(qa, qb):
        return False
    if _SCORED.search(a.label) or _SCORED.search(b.label) or _SCORED.search(qa + " " + qb):
        return False
    kind = normalize_requirement_type(a)
    if kind != normalize_requirement_type(b):
        return False
    if (
        a.minimum_years != b.minimum_years
        or normalize_requirement_minimum_count(a) != normalize_requirement_minimum_count(b)
        or source_key(a.minimum_degree_level or "") != source_key(b.minimum_degree_level or "")
    ):
        return False
    ta, opa = _targets(a)
    tb, opb = _targets(b)
    if source_key(a.label) == source_key(b.label):
        return (ta == tb and (opa == opb or len(ta) <= 1)) or not ta or not tb
    if ta and ta == tb and (opa == opb or len(ta) == 1):
        return True

    # A single preferred degree with alternative fields, repeated by role
    # aliases. Reconstruct alternatives only from an explicit source list.
    longer_quote = max((qa, qb), key=len)
    source_label = max((a.source_excerpt or "", b.source_excerpt or ""), key=len)
    if (
        kind == RequirementType.EDUCATION
        and _single_preferred_degree(longer_quote)
        and a.importance == b.importance == RequirementImportance.PREFERRED
        and a.minimum_degree_level
        and ta and tb
        and (ta <= tb or tb <= ta or "," in source_label or " or " in source_label.lower())
        and all(f" {item} " in f" {longer_quote} " for item in ta | tb)
        and opa != "all_of" and opb != "all_of"
    ):
        return True

    # Document paraphrases from one explicit certificate clause. Never merge
    # separate certificates/thresholds, or unrelated documentary requirements.
    return (
        kind == RequirementType.DOCUMENT
        and normalize_requirement_minimum_count(a) is not None
        and len(_CERTIFICATE_WORD.findall(longer_quote)) == 1
        and bool(_CERTIFICATE_WORD.search(a.label))
        and bool(_CERTIFICATE_WORD.search(b.label))
        and bool(re.search(r"\b(?:completion|rendered services|services rendered)\b", longer_quote))
        and (qa == qb or (ta and tb and (ta <= tb or tb <= ta)))
    )


def _merge(a: RequirementDraft, b: RequirementDraft) -> RequirementDraft:
    # Choose the more complete machine target/label, never sum duplicate weights.
    ta, _ = _targets(a)
    tb, _ = _targets(b)
    chosen = max((a, b), key=lambda item: (
        len(ta) if item is a else len(tb), len(item.label),
    ))
    importance = (
        RequirementImportance.MANDATORY
        if RequirementImportance.MANDATORY in (a.importance, b.importance)
        else RequirementImportance.PREFERRED
        if RequirementImportance.PREFERRED in (a.importance, b.importance)
        else RequirementImportance.INFORMATIONAL
    )
    notes = list(dict.fromkeys(item for item in (a.notes, b.notes) if item))
    quote = max((a.source_excerpt or "", b.source_excerpt or ""), key=len)
    if (
        normalize_requirement_type(a) == RequirementType.EDUCATION
        and _single_preferred_degree(source_key(quote))
        and len(quote) <= 500 and ("," in quote or " or " in quote.lower())
    ):
        full = chosen.model_copy(update={"label": " ".join(quote.split()), "operator": "one_of"})
        if ta | tb <= _targets(full)[0]:
            chosen = full
    return chosen.model_copy(update={
        "importance": importance,
        "weight": max(a.weight, b.weight),
        "evidence_required": a.evidence_required or b.evidence_required,
        "source_excerpt": max((a.source_excerpt or "", b.source_excerpt or ""), key=len),
        "notes": "\n".join(notes) or None,
    })


def reconcile_duplicate_requirements(
    extracted: ExtractedOpportunity, source: str,
) -> tuple[ExtractedOpportunity, int]:
    normalized = f" {source_key(source)} "
    roles: list[RoleDraft] = []
    removed = 0
    for role in extracted.roles:
        unique: list[RequirementDraft] = []
        for req in role.requirements:
            duplicate = next(
                (i for i, old in enumerate(unique) if _duplicate(old, req, normalized)),
                None,
            )
            if duplicate is None:
                unique.append(req)
            else:
                unique[duplicate] = _merge(unique[duplicate], req)
                removed += 1
        roles.append(role.model_copy(update={"requirements": unique}))
    # Team requirements: only exact same source, machine constraints and label.
    team_seen: dict[tuple[object, ...], int] = {}
    team = []
    for req in extracted.team_requirements:
        quote = source_key(req.source_excerpt or "")
        key = (
            quote, req.requirement_type, req.importance, source_key(req.label),
            source_key(req.normalized_value or ""),
            tuple(sorted(source_key(value) for value in req.values or [])),
            req.minimum_count, req.minimum_years, req.operator,
        )
        anchored = len(quote) >= 12 and f" {quote} " in normalized
        if anchored and not _SCORED.search(quote) and key in team_seen:
            index = team_seen[key]
            if req.weight > team[index].weight:
                team[index] = req
            removed += 1
        else:
            if anchored and not _SCORED.search(quote):
                team_seen[key] = len(team)
            team.append(req)
    return extracted.model_copy(update={"roles": roles, "team_requirements": team}), removed


_PROOF_LINK = re.compile(r"\b(?:demonstrated|evidenced|supported|proven|substantiated) by\b")


def linked_proof_groups(
    requirements: Sequence[OpportunityRequirement], source: str,
) -> dict[uuid.UUID, uuid.UUID]:
    """Group only an explicit, unscored experience-and-proof clause for scoring.

    Both requirements remain visible and independently mandatory where required.
    Different excerpts, separately scored criteria, and ambiguous groups stay
    independent. Never interpret a missing certificate as satisfied experience.
    """
    normalized = f" {source_key(source)} "
    by_excerpt: dict[str, list[OpportunityRequirement]] = {}
    for req in requirements:
        quote = source_key(req.source_excerpt or "")
        if (
            len(quote) < 12 or f" {quote} " not in normalized
            or not _PROOF_LINK.search(quote) or _SCORED.search(quote)
            or _SCORED.search(req.label)
            or req.importance == RequirementImportance.INFORMATIONAL
        ):
            continue
        by_excerpt.setdefault(quote, []).append(req)
    result = {}
    for quote, group in by_excerpt.items():
        documents = [r for r in group if r.requirement_type == RequirementType.DOCUMENT]
        experiences = [
            r for r in group if r.requirement_type in {
                RequirementType.EXPERIENCE, RequirementType.PROJECT_EXPERIENCE,
            }
            and not getattr(r, "minimum_years", None)
            and not getattr(r, "minimum_count", None)
        ]
        if len(documents) != 1 or len(experiences) != 1:
            continue
        document, experience = documents[0], experiences[0]
        # Never group a separately stated years threshold with the proof of
        # a particular assignment. When a shared excerpt has multiple criteria,
        # identify the specific experience named immediately before the proof.
        if len(group) != 2 or re.search(r"\byears?\b", quote):
            subject = documentary_proof_subject(document.source_excerpt)
            target = " ".join(filter(None, (
                experience.label, getattr(experience, "normalized_value", None),
                " ".join(getattr(experience, "values_json", None) or []),
            )))
            subject_terms = meaningful_tokens(subject)
            if (
                not subject_terms
                or len(subject_terms & meaningful_tokens(target))
                < max(2, len(subject_terms) * 0.6)
            ):
                continue
        if (
            experience.importance != document.importance
            or not document.minimum_count
            or len(_CERTIFICATE_WORD.findall(quote)) != 1
            or not _CERTIFICATE_WORD.search(document.label)
            or len(_PROOF_LINK.findall(quote)) != 1
        ):
            continue
        result[experience.id] = experience.id
        result[document.id] = experience.id
    return result
