"""Conservative reconciliation of explicitly scored staffing schedules.

A headcount estimate alone is not an authoritative roster. Require corroboration
by repeated, complete scoring schedules with the same named positions and
point totals. Otherwise keep the ordinary extraction unchanged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.models.opportunity_enums import RequirementImportance, RequirementType
from app.schemas.opportunity import (
    ExtractedOpportunity,
    RequirementDraft,
    RoleDraft,
    TeamRequirementDraft,
)

_SCORE = re.compile(
    r"(?:\(\s*|/\s*)(\d+)\s*(?:pts?\.?|marks?|points?)\s*\)?[.;]?\s*$",
    re.IGNORECASE,
)
_HEADER = re.compile(
    r"(?im)^\s*(?:[A-Z0-9]+[.)]\s*)?qualifications of (?:the )?staff\s*"
    r"\(\s*(\d+)\s*(?:pts?\.?|marks?|points?)\s*\)[.;]?\s*$"
)
_END = re.compile(r"(?im)^\s*(?:[A-Z0-9]+[.)]\s*)?adequacy of (?:the )?methodology\b")
_COUNT = re.compile(
    r"\bestimated number of key personnel\s*(?:is\s*)?:?\s*"
    r"(?:[a-z]+\s*\(\s*)?(\d+)\s*\)?\s*(?:experts?|persons?|people|staff|personnel)\b",
    re.IGNORECASE,
)
_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
          "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}


@dataclass(frozen=True)
class ScoredClause:
    text: str
    points: int


@dataclass(frozen=True)
class ScoredRole:
    title: str
    points: int
    clauses: tuple[ScoredClause, ...]


def _key(value: str) -> str:
    value = re.sub(r"\bhe\s*(?:/|or)\s*she\b", "he she", value, flags=re.I)
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def _clean(value: str) -> str:
    return re.sub(r"^\s*(?:[-•✓]+|[a-zA-Z][.)])\s*", "", value).strip(" ;,.")


def _role_key(title: str) -> str:
    return re.sub(r"^(?:an?|the)\s+", "", _key(title))


def _parse_schedule(section: str, headcount: int, points: int) -> tuple[ScoredRole, ...] | None:
    roles: list[ScoredRole] = []
    title: str | None = None
    role_points = 0
    clauses: list[ScoredClause] = []
    pending: list[str] = []

    def finish() -> bool:
        if title is None:
            return True
        if pending or not clauses or sum(item.points for item in clauses) != role_points:
            return False
        roles.append(ScoredRole(title, role_points, tuple(clauses)))
        return True

    for raw_line in section.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        score = _SCORE.search(line)
        if score is None:
            pending.append(line)
            continue
        body = _clean(line[:score.start()])
        amount = int(score.group(1))
        if not 0 < amount <= points:
            return None
        # Named, scored position headings are not qualification sentences.
        heading = (
            not pending
            and bool(body)
            and not line.startswith(("-", "•", "✓"))
            and not re.search(r"\b(?:must|shall|should|required|he|she|have)\b", body, re.I)
            and len(body) <= 100
            and not body.endswith(":")
        )
        if heading:
            if not finish():
                return None
            title = re.sub(r"^(?:an?|the)\s+", "", body, flags=re.I)
            role_points = amount
            clauses = []
            continue
        if title is None:
            return None
        clause = _clean(" ".join([*pending, body]))
        pending = []
        if not clause:
            return None
        clauses.append(ScoredClause(clause, amount))

    if not finish():
        return None
    if len(roles) != headcount or sum(role.points for role in roles) != points:
        return None
    if len({_role_key(role.title) for role in roles}) != headcount:
        return None
    return tuple(roles)


def confirmed_scored_roster(source: str) -> tuple[ScoredRole, ...] | None:
    counts = {int(match.group(1)) for match in _COUNT.finditer(source)}
    if len(counts) != 1:
        return None
    headcount = next(iter(counts))
    if not 1 <= headcount <= 30:
        return None
    schedules: list[tuple[ScoredRole, ...]] = []
    for header in _HEADER.finditer(source):
        end = _END.search(source, header.end(), min(len(source), header.end() + 12000))
        if end is None:
            continue
        section = source[header.end():end.start()]
        # A duplicated section heading (common in Word tables) does not itself
        # constitute a second independent staffing schedule.
        if _HEADER.search(section):
            continue
        result = _parse_schedule(section, headcount, int(header.group(1)))
        if result is None:
            return None
        schedules.append(result)
    if len(schedules) < 2:
        return None

    def fingerprint(schedule: tuple[ScoredRole, ...]) -> tuple[object, ...]:
        return tuple(
            (_role_key(role.title), role.points,
             tuple((_key(clause.text), clause.points) for clause in role.clauses))
            for role in schedule
        )

    # Repeated copies must agree on actual qualification wording, not just count.
    if any(fingerprint(item) != fingerprint(schedules[0]) for item in schedules[1:]):
        return None
    return schedules[0]


def _draft(
    clause: ScoredClause,
    requirement_type: RequirementType,
    *,
    label: str | None = None,
    weight: float | None = None,
    importance: RequirementImportance | None = None,
    **kwargs: object,
) -> RequirementDraft:
    mandatory = bool(re.search(r"\b(?:must|shall|required)\b", clause.text, re.I))
    return RequirementDraft.model_validate({
        "requirement_type": requirement_type,
        "importance": importance or (
            RequirementImportance.MANDATORY if mandatory else RequirementImportance.PREFERRED
        ),
        "label": (label or clause.text)[:500],
        "weight": weight if weight is not None else float(clause.points),
        "source_excerpt": clause.text,
        **kwargs,
    })


def _number(value: str) -> int:
    return int(value) if value.isdigit() else _WORDS.get(value.lower(), 0)


def _clause_requirements(clause: ScoredClause) -> list[RequirementDraft]:
    text = clause.text
    degree = re.fullmatch(
        r"must have\s+(?:an?\s+)?(bachelor|master)(?:['’]s)?(?:\s+degree)?\s+in\s+(.+)",
        text, flags=re.I,
    )
    if degree:
        fields = [part.strip() for part in re.split(r"[,;]|\bor\b", degree.group(2), flags=re.I)
                  if part.strip()]
        if fields and all(
            re.fullmatch(r"[\w -]{2,80}", field)
            and not re.search(r"\b(?:equivalent|related|relevant|other|higher)\b", field, re.I)
            for field in fields
        ):
            return [_draft(
                clause, RequirementType.EDUCATION,
                minimum_degree_level=degree.group(1).lower(),
                values=fields, operator="one_of" if len(fields) > 1 else "match",
            )]

    credentials = re.fullmatch(
        r"(?i:must have)\s+([A-Z]{2,12}(?:\s+(?i:or)\s+[A-Z]{2,12})+)"
        r"(?:\s*\((?i:please attach (?:the )?(?:completion )?certificates?)\))?",
        text,
    )
    if credentials:
        values = re.split(r"\s+or\s+", credentials.group(1), flags=re.I)
        return [_draft(
            clause, RequirementType.CERTIFICATION, values=values,
            operator="one_of", evidence_required="attach" in text.lower(),
        )]

    years = re.search(
        r"\b(?:at least|minimum(?: of)?)\s+(?:[a-z]+\s*\()?\s*(\d+)\s*\)?"
        r"\s+years?\s+of\s+(?:professional\s+)?experience\s+in\s+"
        r"(.+?)(?:\s+proven by\s+(.+))?$",
        text, flags=re.I,
    )
    if years:
        area = years.group(2).strip()
        proof = years.group(3)
        result = [_draft(
            clause, RequirementType.EXPERIENCE,
            label=f"At least {years.group(1)} years of experience in {area}",
            normalized_value=area, minimum_years=float(years.group(1)),
            weight=float(clause.points) * (0.75 if proof else 1.0),
        )]
        if proof:
            # A document title alone does not establish its signature or validity.
            result.append(_draft(
                clause, RequirementType.CUSTOM, label=f"Verify {proof}",
                weight=float(clause.points) * 0.25, evidence_required=True,
            ))
        return result

    documented = re.search(
        r"\bprofessional experience\s+in\s+(.+?)\s+proven by\s+"
        r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
        r"(good completion certificates?)\b",
        text, flags=re.I,
    )
    if documented and _number(documented.group(2)):
        return [
            _draft(
                clause, RequirementType.EXPERIENCE,
                label=f"Professional experience in {documented.group(1)}",
                normalized_value=documented.group(1), weight=float(clause.points) / 2,
            ),
            _draft(
                clause, RequirementType.DOCUMENT,
                label=f"{documented.group(2)} {documented.group(3)} for "
                      f"{documented.group(1)}",
                normalized_value=f"{documented.group(1)} {documented.group(3)}",
                minimum_count=_number(documented.group(2)),
                weight=float(clause.points) / 2, evidence_required=True,
            ),
        ]

    # Membership, practising rights, and other compound conditions are not
    # equivalent to generic credentials. Keep the complete literal condition
    # for verification rather than silently satisfying it.
    return [_draft(clause, RequirementType.CUSTOM, evidence_required=True)]



def _shared_staff_conditions(source: str) -> list[TeamRequirementDraft]:
    """Preserve explicit unscored staff-wide conditions, without inventing roles.

    Only recognize a bounded qualifications/skills/teamwork section immediately
    preceding a scored staff schedule. Collective applicability and proof remain
    for review; a generic credential or similarity cannot satisfy these clauses.
    """
    found: list[TeamRequirementDraft] = []
    for match in re.finditer(
        r"(?im)^\s*(?:\d+\s*\.\s*)?qualifications,\s*skills,\s*and\s*teamwork\s*$",
        source,
    ):
        header = _HEADER.search(source, match.end(), min(len(source), match.end() + 8000))
        if header is None:
            continue
        block = source[match.end():header.start()]
        collecting = False
        for line in block.splitlines():
            line = line.strip()
            if re.fullmatch(r"required skills\s*:", line, re.I):
                collecting = True
                continue
            if re.fullmatch(r"teamwork\s*\(requirement of .+ staff\)\s*:", line, re.I):
                collecting = True
                continue
            if re.match(r"general and specific experience of the firm\b", line, re.I):
                break
            if collecting and line and len(line) <= 500:
                clause = _clean(line)
                if not clause:
                    continue
                found.append(TeamRequirementDraft(
                    requirement_type=RequirementType.CUSTOM,
                    importance=RequirementImportance.MANDATORY,
                    label=f"Staff-wide condition: {clause}"[:500],
                    source_excerpt=clause,
                    weight=1.0,
                ))
    return found


def reconcile_explicit_staffing(
    extracted: ExtractedOpportunity, source: str
) -> ExtractedOpportunity:
    roster = confirmed_scored_roster(source)
    if roster is None:
        return extracted

    roles: list[RoleDraft] = []
    source_key = _key(source)
    for item in roster:
        requirements: list[RequirementDraft] = []
        for clause in item.clauses:
            requirements.extend(_clause_requirements(clause))
        # Keep separately stated, source-grounded requirements from an exactly
        # matching role, but never add another slot for a generic bidder or title
        # alias. Duplicate scored clauses already have authoritative definitions.
        clause_keys = [_key(clause.text) for clause in item.clauses]
        for prior in extracted.roles:
            if _role_key(prior.title) != _role_key(item.title):
                continue
            for requirement in prior.requirements:
                excerpt = _key(requirement.source_excerpt or "")
                if len(excerpt) < 25 or excerpt not in source_key:
                    continue
                if any(excerpt in key or key in excerpt for key in clause_keys):
                    continue
                if not any(_key(req.label) == _key(requirement.label) for req in requirements):
                    requirements.append(requirement)
        roles.append(RoleDraft(
            title=item.title, quantity=1, is_mandatory=True,
            requirements=requirements,
        ))

    # Preserve the full-document extraction's separate team constraints.
    # Explicit staffing evidence does not waive them.
    assignment = re.search(r"(?im)^\s*title of the tender\s*:\s*(.+)$", source)
    team_requirements = list(extracted.team_requirements)
    existing = {
        _key(requirement.source_excerpt or requirement.label)
        for requirement in team_requirements
    }
    for requirement in _shared_staff_conditions(source):
        key = _key(requirement.source_excerpt or requirement.label)
        if key not in existing:
            team_requirements.append(requirement)
            existing.add(key)
    changes: dict[str, object] = {"roles": roles, "team_requirements": team_requirements}
    if assignment:
        title = assignment.group(1).strip()[:500]
        changes.update(
            title=title,
            summary=f"{title} Explicit staffing schedule: "
                    + "; ".join(role.title for role in roles)
                    + ". Review the remaining source and team-level conditions.",
        )
    return extracted.model_copy(update=changes)
