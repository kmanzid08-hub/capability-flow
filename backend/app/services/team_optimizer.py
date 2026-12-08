from dataclasses import dataclass
from heapq import nlargest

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
