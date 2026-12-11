from types import SimpleNamespace
from typing import cast

from app.services.matching import CandidateEvaluation
from app.services.opportunities import _retain_top_candidate_evaluations
from app.services.team_optimizer import (
    RoleCandidateSet,
    TeamOptimizer,
    distinct_assignments,
    staffing_class,
)


def _evaluation(
    person_id: int,
    score: float,
    *,
    mandatory_failed: bool = False,
    mandatory_unverified: bool = False,
    role_relevance_score: float = 0.0,
    supporting_requirement_count: int | None = None,
    domain_evidence_required: bool = False,
    domain_evidence_count: int | None = None,
    comparable_assignment_count: int = 0,
) -> CandidateEvaluation:
    return cast(
        CandidateEvaluation,
        SimpleNamespace(
            person=SimpleNamespace(id=person_id),
            score=score,
            mandatory_pass_rate=1.0,
            preferred_pass_rate=1.0,
            mandatory_failed=mandatory_failed,
            mandatory_unverified=mandatory_unverified,
            requirement_results={},
            role_relevance_score=role_relevance_score,
            supporting_requirement_count=supporting_requirement_count,
            domain_evidence_required=domain_evidence_required,
            domain_evidence_count=domain_evidence_count,
            comparable_assignment_count=comparable_assignment_count,
        ),
    )


def test_candidate_pruning_preserves_global_top_n_across_batches() -> None:
    evaluations: list[CandidateEvaluation] = []
    for person_id, score in enumerate((10.0, 70.0, 30.0, 90.0, 20.0, 80.0, 40.0), start=1):
        evaluations.append(_evaluation(person_id, score))
        if len(evaluations) >= 4:
            _retain_top_candidate_evaluations(evaluations, 2)

    _retain_top_candidate_evaluations(evaluations, 2)

    assert [item.score for item in evaluations] == [90.0, 80.0]


def test_candidate_pruning_preserves_mandatory_ranking_priority() -> None:
    evaluations = [
        _evaluation(1, 99.0, mandatory_failed=True),
        _evaluation(2, 95.0, mandatory_unverified=True),
        _evaluation(3, 40.0),
        _evaluation(4, 30.0),
    ]

    _retain_top_candidate_evaluations(evaluations, 2)

    assert [item.score for item in evaluations] == [40.0, 30.0]


def test_team_optimizer_still_returns_best_distinct_team() -> None:
    optimizer = TeamOptimizer()
    role_sets = [
        RoleCandidateSet(
            role_id="role-a",
            role_title="Role A",
            quantity=1,
            candidates=[
                _evaluation(1, 95.0),
                _evaluation(2, 90.0),
            ],
        ),
        RoleCandidateSet(
            role_id="role-b",
            role_title="Role B",
            quantity=1,
            candidates=[
                _evaluation(1, 99.0),
                _evaluation(3, 85.0),
            ],
        ),
    ]

    options = optimizer.build(role_sets, 1)

    assert len(options) == 1
    assert [assignment.candidate.person.id for assignment in options[0].assignments] == [2, 1]
    assert options[0].score == 94.5


def test_distinct_coverage_never_counts_the_same_person_twice() -> None:
    candidate = _evaluation(1, 99)
    roles = [
        RoleCandidateSet("a", "Role A", 1, [candidate]),
        RoleCandidateSet("b", "Role B", 1, [candidate]),
    ]
    assert len(distinct_assignments(roles)) == 1
    assert TeamOptimizer().build(roles) == []


def test_distinct_coverage_finds_alternating_path_and_excludes_unverified() -> None:
    one = _evaluation(1, 99)
    two = _evaluation(2, 75)
    unknown = _evaluation(3, 100, mandatory_unverified=True)
    roles = [
        RoleCandidateSet("a", "Role A", 1, [one, two]),
        RoleCandidateSet("b", "Role B", 1, [one]),
        RoleCandidateSet("c", "Role C", 1, [unknown]),
    ]
    assert len(distinct_assignments(roles)) == 3
    verified = distinct_assignments(roles, verified_only=True)
    assert len(verified) == 2
    assert {item.candidate.person.id for item in verified} == {1, 2}


def test_credible_staffing_leaves_a_two_percent_candidate_unassigned() -> None:
    strong = _evaluation(1, 84, supporting_requirement_count=3)
    weak = _evaluation(2, 2, mandatory_failed=True, supporting_requirement_count=0)
    partial = _evaluation(3, 90, mandatory_failed=True, supporting_requirement_count=3)
    roles = [
        RoleCandidateSet("finance", "Finance", 1, [strong]),
        RoleCandidateSet("regulatory", "Regulatory", 1, [weak, partial]),
    ]
    options = TeamOptimizer().build_credible(roles)
    assert options
    assert all(len(option.assignments) == 1 for option in options)
    assert options[0].assignments[0].role_id == "finance"
    assert not options[0].mandatory_constraints_satisfied
    assert staffing_class(weak) == "unsupported"
    assert staffing_class(partial) == "partial"


def test_credible_staffing_retains_evidence_backed_unverified_candidates() -> None:
    strong = _evaluation(1, 80, supporting_requirement_count=2)
    potential = _evaluation(
        2, 84, mandatory_unverified=True, supporting_requirement_count=1,
    )
    unsupported = _evaluation(
        3, 99, mandatory_unverified=True, supporting_requirement_count=0,
    )
    roles = [
        RoleCandidateSet("a", "A", 1, [strong]),
        RoleCandidateSet("b", "B", 1, [unsupported, potential]),
    ]
    option = TeamOptimizer().build_credible(roles, 1)[0]
    assert {a.candidate.person.id for a in option.assignments} == {1, 2}
    assert not option.mandatory_constraints_satisfied
    assert staffing_class(potential) == "verification"
    candidates = [unsupported, potential, strong]
    _retain_top_candidate_evaluations(candidates, 3)
    assert [candidate.person.id for candidate in candidates] == [1, 2, 3]


def test_no_positive_evidence_produces_no_staffing_plan() -> None:
    candidate = _evaluation(1, 60, mandatory_unverified=True, supporting_requirement_count=0)
    assert TeamOptimizer().build_credible([RoleCandidateSet("a", "A", 1, [candidate])]) == []


def test_credible_staffing_never_duplicates_a_person() -> None:
    a = _evaluation(1, 99, supporting_requirement_count=2)
    b = _evaluation(2, 90, supporting_requirement_count=2)
    result = TeamOptimizer().build_credible([
        RoleCandidateSet("a", "A", 1, [a, b]),
        RoleCandidateSet("b", "B", 1, [a]),
    ], 1)[0]
    assert len(result.assignments) == 2
    assert {member.candidate.person.id for member in result.assignments} == {1, 2}
    assert result.mandatory_constraints_satisfied


def test_credible_staffing_does_not_assign_generic_academic_only_candidate() -> None:
    academic = _evaluation(
        1, 92, mandatory_unverified=True, supporting_requirement_count=1,
        domain_evidence_required=True, domain_evidence_count=0,
    )
    relevant = _evaluation(
        2, 70, mandatory_unverified=True, supporting_requirement_count=1,
        domain_evidence_required=True, domain_evidence_count=1,
    )
    options = TeamOptimizer().build_credible([
        RoleCandidateSet("a", "A", 1, [academic, relevant]),
    ], 1)
    assert options[0].assignments[0].candidate.person.id == 2
    assert staffing_class(academic) == "partial"


def test_comparable_projects_break_close_ranking_tie_without_overriding_compliance() -> None:
    generic = _evaluation(1, 75, mandatory_unverified=True, supporting_requirement_count=1)
    comparable = _evaluation(
        2, 73, mandatory_unverified=True, supporting_requirement_count=1,
        comparable_assignment_count=2,
    )
    verified = _evaluation(3, 50, supporting_requirement_count=1)
    options = [generic, comparable, verified]
    _retain_top_candidate_evaluations(options, 3)
    assert [option.person.id for option in options] == [3, 2, 1]
