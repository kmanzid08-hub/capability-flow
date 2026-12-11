from collections.abc import Iterable
from dataclasses import dataclass
from heapq import nlargest

from app.models.opportunity_enums import MatchStatus
from app.services.matching import CandidateEvaluation


@dataclass(frozen=True)
class RoleCandidateSet:
    role_id: object
    role_title: str
    quantity: int
    candidates: list[CandidateEvaluation]


@dataclass(frozen=True)
class TeamAssignment:
    role_id: object
    role_title: str
    candidate: CandidateEvaluation


@dataclass(frozen=True)
class TeamOption:
    score: float
    assignments: list[TeamAssignment]
    mandatory_constraints_satisfied: bool


def distinct_assignments(
    role_sets: list[RoleCandidateSet], *, verified_only: bool = False,
) -> list[TeamAssignment]:
    """Maximum cardinality bipartite assignment over the retained candidate pool.

    Alternating paths avoid counting one consultant twice, even when the same
    consultant leads several role rankings. This measures coverage, not the
    maximum-weight solution or satisfaction of collective constraints.
    """
    slots = [
        (role.role_id, role.role_title, [
            candidate for candidate in role.candidates
            if not verified_only or (
                not candidate.mandatory_failed and not candidate.mandatory_unverified
            )
        ])
        for role in role_sets for _ in range(role.quantity)
    ]
    owners: dict[object, int] = {}
    assigned: dict[int, CandidateEvaluation] = {}
    for root in range(len(slots)):
        queue = [root]
        seen_slots = {root}
        paths: dict[object, tuple[int, CandidateEvaluation]] = {}
        found = False
        for slot in queue:
            for candidate in slots[slot][2]:
                person_id = candidate.person.id
                if person_id in paths:
                    continue
                paths[person_id] = (slot, candidate)
                owner = owners.get(person_id)
                if owner is None:
                    while True:
                        target_slot, target_candidate = paths[person_id]
                        previous = assigned.get(target_slot)
                        assigned[target_slot] = target_candidate
                        owners[person_id] = target_slot
                        if previous is None:
                            break
                        person_id = previous.person.id
                    found = True
                    break
                if owner not in seen_slots:
                    seen_slots.add(owner)
                    queue.append(owner)
            if found:
                break
    return [
        TeamAssignment(slots[slot][0], slots[slot][1], candidate)
        for slot, candidate in sorted(assigned.items())
    ]


def has_positive_role_evidence(candidate: CandidateEvaluation) -> bool:
    """Do not treat unverified generic evidence or a numerical fit as eligibility."""
    count = getattr(candidate, "supporting_requirement_count", None)
    if count is not None:
        return count > 0
    return any(
        result.evidence and result.status in {MatchStatus.MATCHED, MatchStatus.PARTIAL}
        for result in candidate.requirement_results.values()
    )


def evidence_rank_score(candidate: CandidateEvaluation) -> float:
    """Small bounded tie-break for comparable project evidence, not a compliance pass."""
    return candidate.score + min(
        8.0, getattr(candidate, "comparable_assignment_count", 0) * 2.0,
    )


def staffing_class(candidate: CandidateEvaluation) -> str:
    if not has_positive_role_evidence(candidate):
        return "unsupported"
    if candidate.mandatory_failed or (
        getattr(candidate, "domain_evidence_required", False)
        and not getattr(candidate, "domain_evidence_count", 0)
    ):
        return "partial"
    if candidate.mandatory_unverified:
        return "verification"
    return "qualified"


def credible_role_sets(role_sets: list[RoleCandidateSet]) -> list[RoleCandidateSet]:
    return [
        RoleCandidateSet(role.role_id, role.role_title, role.quantity, [
            candidate for candidate in role.candidates
            if staffing_class(candidate) in {"qualified", "verification"}
        ])
        for role in role_sets
    ]


class TeamOptimizer:
    """Bounded beam search for globally coherent team composition.

    The previous Cartesian search considered only the top eight candidates per role. That
    can exclude a valid team when several roles compete for the same people. Beam search
    keeps the search bounded while allowing candidates deeper in each role ranking to solve
    those conflicts.
    """

    candidate_depth = 40
    beam_width = 1200

    def build(
        self,
        role_sets: list[RoleCandidateSet],
        max_options: int | None = 3,
    ) -> list[TeamOption]:
        slots: list[tuple[object, str, list[CandidateEvaluation]]] = []
        for role_set in role_sets:
            for _ in range(role_set.quantity):
                slots.append(
                    (
                        role_set.role_id,
                        role_set.role_title,
                        role_set.candidates[: self.candidate_depth],
                    )
                )
        if not slots or any(not candidates for _, _, candidates in slots):
            return []

        # (assignments, used person ids, sum score, confirmed mandatory failures,
        # mandatory verification items)
        beam: list[tuple[list[TeamAssignment], set[object], float, int, int]] = [
            ([], set(), 0.0, 0, 0)
        ]
        for role_id, role_title, candidates in slots:
            expanded_states = (
                (
                    [*assignments, TeamAssignment(role_id, role_title, candidate)],
                    {*used_ids, candidate.person.id},
                    score_sum + candidate.score,
                    failures + int(candidate.mandatory_failed),
                    unverified + int(candidate.mandatory_unverified),
                )
                for assignments, used_ids, score_sum, failures, unverified in beam
                for candidate in candidates
                if candidate.person.id not in used_ids
            )

            slot_count = len(beam[0][0]) + 1
            beam = nlargest(
                self.beam_width,
                expanded_states,
                key=lambda item: (
                    -item[3],
                    -item[4],
                    item[2] / slot_count,
                ),
            )
            if not beam:
                break

        options = [
            TeamOption(
                score=round(score_sum / len(assignments), 2),
                assignments=assignments,
                mandatory_constraints_satisfied=failures == 0,
            )
            for assignments, _, score_sum, failures, _ in beam
        ]
        # Include a full distinct assignment if the bounded beam missed one.
        # A verified-only witness also protects against candidate-depth pruning.
        signatures = {
            tuple(item.candidate.person.id for item in opt.assignments) for opt in options
        }
        for verified_only in (True, False):
            witness = distinct_assignments(role_sets, verified_only=verified_only)
            if len(witness) != len(slots):
                continue
            signature = tuple(item.candidate.person.id for item in witness)
            if signature in signatures:
                continue
            signatures.add(signature)
            options.append(TeamOption(
                score=round(sum(item.candidate.score for item in witness) / len(witness), 2),
                assignments=witness,
                mandatory_constraints_satisfied=all(
                    not item.candidate.mandatory_failed for item in witness
                ),
            ))
        options.sort(
            key=lambda item: (
                item.mandatory_constraints_satisfied,
                -sum(item.candidate.mandatory_unverified for item in item.assignments),
                item.score,
            ),
            reverse=True,
        )
        return options if max_options is None else options[:max_options]

    def build_credible(
        self, role_sets: list[RoleCandidateSet], max_options: int | None = 3,
    ) -> list[TeamOption]:
        """Construct evidence-supported partial or complete teams, allowing vacancies.

        Never assign a candidate with a mandatory gap or no positive role evidence.
        Keep partial candidates in the separate role rankings, not the staffing plan.
        """
        eligible = credible_role_sets(role_sets)
        slots = [
            (role.role_id, role.role_title, role.candidates[: self.candidate_depth])
            for role in eligible for _ in range(role.quantity)
        ]
        if not slots:
            return []
        beam: list[tuple[list[TeamAssignment], set[object], int, float]] = [
            ([], set(), 0, 0.0)
        ]
        def expansions(
            states: list[tuple[list[TeamAssignment], set[object], int, float]],
            role_id: object, title: str, candidates: list[CandidateEvaluation],
        ) -> Iterable[tuple[list[TeamAssignment], set[object], int, float]]:
            for assignments, used, verified, score in states:
                yield assignments, used, verified, score
                for candidate in candidates:
                    if candidate.person.id in used:
                        continue
                    yield (
                        [*assignments, TeamAssignment(role_id, title, candidate)],
                        {*used, candidate.person.id},
                        verified + int(not candidate.mandatory_unverified),
                        score + candidate.score,
                    )

        for role_id, title, candidates in slots:
            beam = nlargest(
                self.beam_width, expansions(beam, role_id, title, candidates),
                key=lambda item: (
                    item[2], len(item[0]),
                    sum(evidence_rank_score(a.candidate) for a in item[0]),
                    item[3],
                ),
            )

        # Exact cardinality witnesses protect against beam depth truncation.
        witnesses = [
            distinct_assignments(eligible, verified_only=True),
            distinct_assignments(eligible),
        ]
        for witness in witnesses:
            beam.append((
                witness,
                {item.candidate.person.id for item in witness},
                sum(not item.candidate.mandatory_unverified for item in witness),
                sum(item.candidate.score for item in witness),
            ))
        beam.sort(key=lambda item: (
            item[2], len(item[0]),
            sum(evidence_rank_score(a.candidate) for a in item[0]),
            item[3],
        ), reverse=True)
        options: list[TeamOption] = []
        seen: set[tuple[tuple[str, str], ...]] = set()
        for assignments, _, verified, score in beam:
            if not assignments:
                continue
            signature = tuple(sorted(
                (str(item.role_id), str(item.candidate.person.id)) for item in assignments
            ))
            if signature in seen:
                continue
            seen.add(signature)
            options.append(TeamOption(
                score=round(score / len(assignments), 2),
                assignments=assignments,
                mandatory_constraints_satisfied=verified == len(slots),
            ))
            if max_options is not None and len(options) >= max_options:
                break
        return options
