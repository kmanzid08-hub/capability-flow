"""Source-preserving component and positive evidence helpers.

A mention is a retrieval hint, not proof. Only explicit personal duties/skills
can support a positive skill finding; project context can support review.
Mixed alternatives and ambiguous duration scopes remain reviewable.
"""
from __future__ import annotations

import re
from functools import lru_cache

from app.services.matching_semantics import meaningful_tokens, normalize_text, semantic_strength

# Narrow acronym expansions, not domain-wide equivalences.
_ACRONYMS = {
    "npv": "net present value",
    "irr": "internal rate of return",
    "capex": "capital expenditure",
    "opex": "operating expenditure",
    "eia": "environmental impact assessment",
    "vfm": "value for money",
}
_NEGATIVE = re.compile(
    r"\b(?:no|not|never|without|lack(?:s|ed|ing)?|unfamiliar with|"
    r"did not|has not|not responsible for)\b",
    re.I,
)
_UNCERTAIN = re.compile(
    r"\b(?:would|will|proposed|planned|intended|to be conducted|"
    r"training in|exposure to|familiar with|assisted with)\b",
    re.I,
)
_ACTION = re.compile(
    r"\b(?:performed|conducted|prepared|developed|built|calculated|"
    r"analysed|analyzed|led|managed|implemented|designed|evaluated|"
    r"assessed|delivered|provided|mapped|reviewed|undertook|"
    r"performed|carried out|responsible for)\b",
    re.I,
)
_CLAUSE = re.compile(r"[\n;•]+|(?<=[.!?])\s+")
_SHARED = re.compile(
    r"^([\w -]{2,50})\s+(?:and|/)\s+([\w -]{2,50})\s+"
    r"(analysis|analyses|modelling|modeling|calculations|forecasting)$",
    re.I,
)


@lru_cache(maxsize=2048)
def canonical_phrase(value: str) -> str:
    value = normalize_text(value)
    value = re.sub(r"\boperational expenditure\b", "operating expenditure", value)
    value = re.sub(r"\bmodelling\b", "modeling", value)
    value = re.sub(r"\bprogram(?:me)?s?\b", "program", value)
    value = re.sub(r"\bstrategic planning\b", "strategic plan", value)
    value = re.sub(r"\b(?:analyses|analysed|analyzed|analyzing|analysing)\b", "analysis", value)
    value = re.sub(r"\b(?:calculate[d]?|calculating|calculations?)\b", "calculation", value)
    value = re.sub(r"\b(?:modeled|modelled|modelling)\b", "modeling", value)
    value = re.sub(r"\b(?:budgets|budgeted)\b", "budgeting", value)
    return re.sub(
        r"\b(?:npv|irr|capex|opex|eia|vfm)\b",
        lambda match: _ACRONYMS[match.group(0)], value,
    )


def component_groups(
    label: str, targets: list[str], operator: str, source_excerpt: str | None = None,
) -> list[list[str]]:
    """Return AND groups of OR alternatives only for uncomplicated lists.

    Model-provided values are not allowed to replace explicit skill lists.
    Unrecognised syntax is retained as a full phrase, not silently weakened.
    Slash pairs such as CAPEX/OPEX require both when the common activity is
    explicit; other ambiguous slash constructs remain a single phrase.
    """
    clean = re.sub(
        r"\((?:NPV|IRR|CAPEX|OPEX|EIA|VFM)\)", "", label, flags=re.I,
    )
    clean = re.sub(
        r"^(?:sound practical understanding of|demonstrated expertise in|"
        r"knowledge of|skills? (?:in|such as)|proficiency in)\s+", "", clean, flags=re.I,
    ).strip(" .;")
    if "," not in clean or "(" in clean or ")" in clean:
        if len(targets) > 1 and operator == "all_of":
            return [[item] for item in targets]
        # Preserve an explicit conjunction even if the AI shortened its target.
        if (
            "," not in clean and "(" not in clean
            and " or " not in clean.lower() and "/" not in clean
            and not re.search(r"\b(?:monitoring and evaluation|research and development)\b",
                              clean, re.I)
            and re.search(r"\s+and\s+", clean, re.I)
        ):
            shared = _SHARED.fullmatch(clean)
            if shared:
                left, right, activity = shared.groups()
                return [[f"{left} {activity}"], [f"{right} {activity}"]]
            parts = re.split(r"\s+and\s+", clean, flags=re.I)
            if 2 <= len(parts) <= 5 and all(0 < len(part.split()) <= 10 for part in parts):
                return [[part] for part in parts]
        return [targets or [clean]]
    # A comma list is only safe to decompose when no nested list/conditions occur.
    if re.search(r"\b(?:unless|except|including|such as|at least|either)\b", clean, re.I):
        return [[item] for item in targets] if operator == "all_of" else [targets or [clean]]
    parts = [re.sub(r"^(?:and|or)\s+", "", part.strip(), flags=re.I)
             for part in clean.split(",") if part.strip()]
    if len(parts) > 15 or any(len(part.split()) > 12 for part in parts):
        return [[item] for item in targets] if operator == "all_of" else [targets or [clean]]
    if operator == "one_of" and re.search(r",\s*or\s+", clean, re.I):
        return [parts]
    groups: list[list[str]] = []
    for part in parts:
        shared = _SHARED.fullmatch(part.replace("/", " / "))
        if shared:
            left, right, activity = shared.groups()
            left, right = left.strip(), right.strip()
            wording = canonical_phrase(source_excerpt or "")
            # Slash may summarize an explicit alternative in the source. Do not
            # infer alternatives solely from the model's slash punctuation.
            alternative = (
                canonical_phrase(left) + " or " + canonical_phrase(right)
            )
            if "/" in part and alternative in wording:
                groups.append([f"{left} {activity}", f"{right} {activity}"])
            else:
                groups.extend([[f"{left} {activity}"], [f"{right} {activity}"]])
        elif re.search(r"\s+or\s+", part, re.I):
            groups.append(re.split(r"\s+or\s+", part, flags=re.I))
        else:
            groups.append([part])
    return groups or [targets or [clean]]


@lru_cache(maxsize=1024)
def _safe_clauses(text: str, require_action: bool = False) -> tuple[str, ...]:
    """Parse a field once even when it is evaluated against many requirements."""
    return tuple(
        clause.strip() for clause in _CLAUSE.split(text)
        if clause.strip()
        and not _NEGATIVE.search(clause)
        and not _UNCERTAIN.search(clause)
        and (not require_action or _ACTION.search(clause))
    )


@lru_cache(maxsize=4096)
def positive_clause(
    text: str | None, target: str, *, require_action: bool = False,
) -> tuple[float, str | None]:
    """Best supporting clause. Exclude explicit negative/future/hypothetical claims."""
    if not text or not target:
        return 0.0, None
    best: tuple[float, str | None] = (0.0, None)
    needle = canonical_phrase(target)
    for clause in _safe_clauses(text, require_action):
        haystack = canonical_phrase(clause)
        score = semantic_strength(haystack, needle)
        # Approximate overlap alone is review evidence. Full positive strength
        # requires all requested terms or an explicit recognized equivalent.
        if score >= 0.88 and score < 0.92:
            if not meaningful_tokens(needle) <= meaningful_tokens(haystack):
                score = 0.84
        if score > best[0]:
            best = score, clause[:350]
    return best


def scoped_experience_targets(
    label: str, source_excerpt: str | None,
) -> tuple[str, str] | None:
    """Detect a separately stated experience clause after a duration clause.

    E.g. '7 years in X, and experience of Y' does not require seven years of Y.
    Only use the distinction if both areas are present in the extracted label.
    """
    if not source_excerpt:
        return None
    match = re.search(
        r"\byears?\s+(?:working\s+)?(?:of\s+)?experience\s+"
        r"(?:in\s+)?(?:the field of\s+)?(.+?)"
        r",?\s+and\s+(?:an?\s+)?experience\s+(?:of|in)\s+([^;.\n]+)",
        " ".join(source_excerpt.split()), re.I,
    )
    if not match:
        return None
    primary, additional = match.groups()
    additional = re.split(r",\s*(?:demonstrated|supported|evidenced|proven)\s+by",
                          additional, maxsplit=1, flags=re.I)[0]
    primary = primary.strip(" ,")
    additional = additional.strip(" ,")
    label_norm = canonical_phrase(label)
    if not primary or not additional:
        return None
    # Both concepts must actually appear in the requirement, not merely in a
    # neighbouring sentence accidentally included in an excerpt.
    primary_terms = set(canonical_phrase(primary).split()) - {"and", "or", "in", "of"}
    extra_terms = set(canonical_phrase(additional).split()) - {"and", "or", "in", "of"}
    words = set(label_norm.split())
    if len(primary_terms & words) < max(2, len(primary_terms) // 2):
        return None
    if len(extra_terms & words) < max(2, len(extra_terms) // 2):
        return None
    return primary, additional


@lru_cache(maxsize=1024)
def _joined_context(texts: tuple[str | None, ...]) -> str:
    return canonical_phrase(" ".join(
        clause for value in texts if value for clause in _safe_clauses(value)
    ))


def record_strength(texts: tuple[str | None, ...], target: str) -> float:
    """Score evidence within one assignment, without joining unrelated CVs.

    A split-field match (title/sector/duties) is a review signal only.
    """
    alternatives = [target]
    scoped = re.fullmatch(
        r"(.+?)\s+(development|management)\s+and/or\s+(development|management)",
        target, re.I,
    )
    if scoped:
        prefix, left, right = scoped.groups()
        alternatives = [f"{prefix} {left}", f"{prefix} {right}"]
    scores = []
    for alternative in alternatives:
        # Generic action words describe an activity, not its domain.
        alternative = re.sub(
            r"^(?:rendering|providing|carrying out|undertaking)\s+", "", alternative,
            flags=re.I,
        )
        alternative = re.sub(r"\s+services$", "", alternative, flags=re.I)
        direct = max((positive_clause(value, alternative)[0] for value in texts), default=0.0)
        if direct >= 0.88:
            scores.append(direct)
            continue
        # Do not concatenate negative or hypothetical claims into positive evidence.
        joined = semantic_strength(_joined_context(texts), canonical_phrase(alternative))
        scores.append(max(direct, min(0.84, joined)))
    return max(scores, default=0.0)


def documentary_proof_subject(source_excerpt: str | None) -> str | None:
    """Return the subject of an explicit experience-to-certificate proof link.

    A shared bullet may include a duration criterion followed by a distinct
    assignment experience. Bind the certificates to the latter, not to an
    arbitrary generic certificate or all experience in the bullet.
    """
    if not source_excerpt:
        return None
    quote = " ".join(source_excerpt.split())
    links = list(re.finditer(
        r"\b(?:demonstrated|evidenced|supported|proven|substantiated)\s+by\b",
        quote, re.I,
    ))
    if len(links) != 1:
        return None
    link = links[0]
    suffix = quote[link.end():]
    certificate = r"\b(?:certificates?|reference letters?)\b"
    if len(re.findall(certificate, quote, re.I)) != 1 or not re.search(
        certificate, suffix, re.I,
    ):
        return None
    prefix = quote[:link.start()].strip(" ,;")
    clauses = list(re.finditer(r"\bexperience\s+(?:of|in|with)\s+", prefix, re.I))
    if not clauses:
        return None
    subject = prefix[clauses[-1].end():].strip(" ,;.")
    subject = re.sub(
        r"^(?:the field of|rendering|providing|conducting|undertaking|delivering)\s+",
        "", subject, flags=re.I,
    )
    subject = re.sub(r"\s+services$", "", subject, flags=re.I).strip()
    if (
        not 2 <= len(subject.split()) <= 18
        or re.search(r"[;.]|\byears?\b", subject, re.I)
    ):
        return None
    return subject


def duration_is_strict(label: str, source_excerpt: str | None, minimum: float) -> bool:
    """Apply a strict threshold only when explicit wording refers to that duration."""
    if minimum <= 0:
        return False
    words = {
        "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
        "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    }
    pattern = re.compile(
        r"\b(?:more than|over|greater than)\s+"
        r"(\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten)"
        r"(?:\s*\(\d+\))?\s+years?\b",
        re.I,
    )
    # Require a duration in the label before borrowing a source threshold.
    texts = [label]
    if source_excerpt and re.search(r"\byears?\b", label, re.I):
        texts.append(source_excerpt)
    for value in texts:
        matches = pattern.findall(value)
        if len(matches) == 1:
            token = matches[0].lower()
            number = float(words[token]) if token in words else float(token)
            if number == minimum:
                return True
    return False
