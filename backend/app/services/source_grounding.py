"""Conservative role reconciliation and source provenance checks.

Only merge aliases supported by an explicit source heading. A slash or similar
job title in model output alone is not evidence of a shared staffing slot.
"""
import re
import unicodedata
from dataclasses import dataclass

from app.models.opportunity_enums import RequirementImportance
from app.schemas.opportunity import (
    ExtractedOpportunity,
    RequirementDraft,
    RoleDraft,
    TeamRequirementDraft,
)


def source_key(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(re.findall(r"\w+", value))


def _heading(line: str) -> str:
    line = re.sub(r"^\s*(?:\(\d+\)|\d+[.)]|[a-z][.)]|[-•])\s*", "", line, flags=re.I)
    return source_key(line)


_STAFFING_HEADER = re.compile(
    r"^\s*(?:\d+(?:\.\d+)*\.?\s*)?"
    r"(?:key\s+(?:technical\s+)?(?:required\s+)?(?:experts|personnel)"
    r"|(?:key\s+)?(?:technical\s+)?staffing requirements)"
    r"\s*(?::\s*(.*?))?\s*$",
    re.I,
)
_QUALIFICATION_LINE = re.compile(
    r"^(?:qualifications?\s*:|experience\s*:|"
    r"(?:the\s+.{1,100}?\s+)?(?:must|should|shall)\b|"
    r"(?:minimum|at least|more than|over)\b|\d+\+?\s+years\b|"
    r"(?:bachelor|master|degree|diploma)\b)",
    re.I,
)


@dataclass(frozen=True)
class StaffingHeading:
    title: str
    body: str


def staffing_headings(source: str) -> tuple[StaffingHeading, ...]:
    """Recognize explicit key-expert sections, including DOCX lost numbering.

    Require at least two distinct title-like lines immediately followed by
    qualifications. This is a conservative structural hint, not a claim that
    all other procurement formats have no staffing schedule.
    """
    lines = [line.strip() for line in source.splitlines() if line.strip()]
    schedules: list[tuple[StaffingHeading, ...]] = []
    for index, line in enumerate(lines):
        if not _STAFFING_HEADER.fullmatch(line):
            continue
        section = lines[index + 1:index + 100]
        positions: list[tuple[int, str]] = []
        for i, raw in enumerate(section[:-1]):
            # Stop at a new numbered major section or an explicit new section.
            if re.match(r"^\d+\.\d*\.?\s+\S", raw) or _STAFFING_HEADER.fullmatch(raw):
                break
            title = re.sub(r"^\s*(?:\(\d+\)|\d+[.)])\s*", "", raw).strip()
            if (
                1 <= len(title.split()) <= 12
                and len(title) <= 140
                and not title.endswith((":", ".", ";", "?"))
                and not _QUALIFICATION_LINE.match(title)
                and not re.search(r"\b(?:must|shall|should|have|has|will)\b", title, re.I)
                and re.fullmatch(r"[\w /,&()'-]+", title)
                and _QUALIFICATION_LINE.match(section[i + 1].lstrip("-• "))
            ):
                positions.append((i, title))
        if len(positions) < 2:
            continue
        if len({source_key(title) for _, title in positions}) != len(positions):
            continue
        schedules.append(tuple(
            StaffingHeading(title, "\n".join(section[start + 1:end]))
            for (start, title), end in zip(
                positions, [i for i, _ in positions[1:]] + [len(section)], strict=True
            )
        ))
    if not schedules:
        return ()
    first = schedules[0]
    if any(
        [source_key(item.title) for item in schedule] != [
            source_key(item.title) for item in first
        ] for schedule in schedules[1:]
    ):
        return ()
    return first


def staffing_context(source: str) -> str:
    headings = staffing_headings(source)
    if not headings:
        return ""
    return "Explicit key-expert headings found in the full source: " + "; ".join(
        item.title for item in headings
    ) + ". These are context only; extract qualifications only from this chunk."


def _aliases(title: str) -> set[str]:
    return {source_key(part) for part in title.split("/") if source_key(part)}


def _requirement_key(req: RequirementDraft) -> tuple[object, ...]:
    return (
        req.requirement_type,
        req.importance,
        source_key(req.normalized_value or req.label),
        source_key(req.label),
        tuple(sorted(source_key(value) for value in (req.values or []))),
        req.minimum_years,
        req.minimum_count,
        req.minimum_degree_level,
        req.operator,
        req.evidence_required,
    )


@dataclass(frozen=True)
class SourceReview:
    verified: int
    missing_excerpt: int
    unsupported_excerpt: int
    mandatory_review: int
    merged_roles: int
    expected_role_headings: list[str]
    missing_role_headings: list[str]
    findings: list[str]

    def as_json(self) -> dict[str, object]:
        return {
            "verified": self.verified,
            "missing_excerpt": self.missing_excerpt,
            "unsupported_excerpt": self.unsupported_excerpt,
            "mandatory_review": self.mandatory_review,
            "merged_roles": self.merged_roles,
            "expected_role_headings": self.expected_role_headings,
            "missing_role_headings": self.missing_role_headings,
            "findings": self.findings,
        }


def reconcile_source_roles(
    extracted: ExtractedOpportunity, source: str
) -> tuple[ExtractedOpportunity, int]:
    lines = [_heading(line) for line in source.splitlines() if line.strip()]
    headings = set(lines)
    # Explicit staffing section labels sometimes contain a role name, followed
    # by the first actual position heading (e.g. "Key required experts: Team
    # Leader", "Lead consultant"). Word's numbering may be absent in raw text.
    header_pairs: set[tuple[str, str]] = set()
    source_lines = source.splitlines()
    for index, line in enumerate(source_lines):
        match = re.match(
            r"^\s*(?:\d+(?:\.\d+)*\.?\s*)?"
            r"(?:key\s+(?:technical\s+)?(?:required\s+)?(?:experts|personnel)"
            r"|(?:key\s+)?(?:technical\s+)?staffing requirements)"
            r"\s*:\s*(.+?)\s*$",
            line,
            re.I,
        )
        if not match:
            continue
        tail = source_key(match.group(1))
        # Look at the first actual named role only, not all later positions.
        later = source_lines[index + 1:index + 7]
        for item in later:
            key = _heading(item)
            if not key or re.fullmatch(
                r"(?:the )?(?:firm|company|firm or company|consultant|bidder)"
                r" (?:should|shall|must) have",
                key,
            ):
                continue
            header_pairs.add((tail, key))
            break

    roles = list(extracted.roles)
    consumed: set[int] = set()
    replacements: dict[int, RoleDraft] = {}
    merge_count = 0
    for i, role in enumerate(roles):
        if i in consumed:
            continue
        # Prefer a composite role only when the document explicitly names the
        # composite, or its two aliases are anchored to the staffing header.
        parts = _aliases(role.title)
        key = source_key(role.title)
        if len(parts) != 2 or role.quantity != 1:
            continue
        exact_composite = key in headings
        header_alias = any(a in parts and b in parts and a != b for a, b in header_pairs)
        if not (exact_composite or header_alias):
            continue
        # Never merge independently listed slots, numbered roles, or
        # differently quantified roles.
        if parts <= headings:
            continue
        duplicates = [
            j for j, other in enumerate(roles)
            if j != i and j not in consumed and j not in replacements and other.quantity == 1
            and source_key(other.title) in parts
            and (source_key(other.title) not in headings or header_alias)
        ]
        if not duplicates:
            continue
        requirements = list(role.requirements)
        keys = {_requirement_key(req) for req in requirements}
        for j in duplicates:
            other = roles[j]
            for req in other.requirements:
                req_key = _requirement_key(req)
                if req_key not in keys:
                    requirements.append(req)
                    keys.add(req_key)
            consumed.add(j)
        merge_count += len(duplicates)
        replacements[i] = role.model_copy(update={
            "requirements": requirements,
            "is_mandatory": role.is_mandatory or any(
                roles[j].is_mandatory for j in duplicates
            ),
        })
    merged = [replacements.get(i, role) for i, role in enumerate(roles) if i not in consumed]
    return extracted.model_copy(update={"roles": merged}), merge_count


SOURCE_REVIEW_PREFIX = "[Source verification] "


def requirement_source_issue(
    req: RequirementDraft | TeamRequirementDraft, normalized_source: str,
) -> str | None:
    """Check quotation presence and explicit numeric years, not semantic entailment."""
    excerpt = source_key(req.source_excerpt or "")
    if not excerpt:
        return "No source excerpt"
    if len(excerpt) < 8 or f" {excerpt} " not in normalized_source:
        return "Excerpt not located verbatim in source"
    if req.minimum_years is not None:
        raw = req.source_excerpt or ""
        years = {
            float(match.group(1))
            for match in re.finditer(r"\b(\d+(?:\.\d+)?)\s*\)?\s*\+?\s*years?\b", raw, re.I)
        }
        if years and req.minimum_years not in years:
            return "Extracted minimum years differs from the quoted source"
        if not years:
            return "Minimum years not established by the quoted source"
    return None


def review_source_requirements(
    extracted: ExtractedOpportunity, source: str, merged_roles: int = 0
) -> SourceReview:
    normalized = f" {source_key(source)} "
    verified = missing = unsupported = mandatory_review = 0
    findings: list[str] = []
    rows = [
        (role.title, req) for role in extracted.roles for req in role.requirements
    ] + [("Team", req) for req in extracted.team_requirements]
    for title, req in rows:
        if req.importance == RequirementImportance.INFORMATIONAL:
            continue
        reason = requirement_source_issue(req, normalized)
        if reason is None:
            verified += 1
            continue
        if not req.source_excerpt:
            missing += 1
        else:
            unsupported += 1
        if req.importance == RequirementImportance.MANDATORY:
            mandatory_review += 1
        findings.append(f"{title}: {reason} - {req.label}")
    expected = [item.title for item in staffing_headings(source)]
    extracted_keys = {source_key(role.title) for role in extracted.roles}
    missing_roles = [
        title for title in expected
        if source_key(title) not in extracted_keys and not any(
            source_key(title) in _aliases(role.title) for role in extracted.roles
        )
    ]
    findings.extend(f"Explicit staffing heading not extracted: {title}" for title in missing_roles)
    return SourceReview(
        verified, missing, unsupported, mandatory_review, merged_roles,
        expected, missing_roles, findings,
    )


def reconcile_preferred_requirements(
    extracted: ExtractedOpportunity, source: str,
) -> tuple[ExtractedOpportunity, int]:
    """Correct explicit preference wording; never weaken an ambiguous clause.

    A minimum degree in a preferred clause (e.g. "should ideally have at
    least a Master's") describes the preferred level, not a mandatory gate.
    Mixed mandatory/preferred excerpts are deliberately left unchanged.
    """
    source_normal = f" {source_key(source)} "
    corrected = 0
    roles: list[RoleDraft] = []
    for role in extracted.roles:
        requirements: list[RequirementDraft] = []
        for req in role.requirements:
            raw = req.source_excerpt or ""
            quoted = source_key(raw)
            explicit_ideal = bool(re.search(
                r"\b(?:should|would) ideally (?:have|hold|possess)\b", quoted,
            ))
            hard_words = bool(re.search(
                r"\b(?:must|shall|required|mandatory|compulsory)\b", quoted,
            ))
            if (
                req.importance == RequirementImportance.MANDATORY
                and len(quoted) >= 12 and f" {quoted} " in source_normal
                and explicit_ideal and not hard_words
                and req.requirement_type.value == "education"
                and not re.search(r"[.;]\s+\S", raw)
            ):
                req = req.model_copy(update={"importance": RequirementImportance.PREFERRED})
                corrected += 1
            requirements.append(req)
        roles.append(role.model_copy(update={"requirements": requirements}))
    return extracted.model_copy(update={"roles": roles}), corrected
