import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.services.matching import CandidateEvaluation
from app.services.profile_deduplication import record_key
from app.services.team_optimizer import RoleCandidateSet, TeamOptimizer


def candidate(person_id: uuid.UUID, score: float, *, unverified: bool = False):
    return CandidateEvaluation(
        SimpleNamespace(id=person_id), score, 1.0, 1.0, False, unverified, {},
        supporting_requirement_count=1,
    )


def test_global_weighted_solution_beyond_beam() -> None:
    a, b, c = (uuid.uuid4() for _ in range(3))
    roles = [
        RoleCandidateSet("lead", "Lead", 1, [candidate(a, 100), candidate(b, 98)]),
        RoleCandidateSet("expert", "Expert", 1, [candidate(a, 99), candidate(c, 60)]),
    ]
    optimizer = TeamOptimizer()
    optimizer.candidate_depth = 1
    optimizer.beam_width = 1
    best = optimizer.build_credible(roles)[0]
    assert best.score == 98.5
    assert {a.candidate.person.id for a in best.assignments} == {a, b}


def test_verified_first_and_no_repeated_person() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    roles = [
        RoleCandidateSet("lead", "Lead", 1, [candidate(a, 100, unverified=True), candidate(b, 30)]),
        RoleCandidateSet("other", "Other", 1, [candidate(a, 50)]),
    ]
    best = TeamOptimizer().build_credible(roles)[0]
    assert best.mandatory_constraints_satisfied
    assert len({a.candidate.person.id for a in best.assignments}) == 2


def test_exact_keys_preserve_renewals_and_details() -> None:
    first = SimpleNamespace(name="Credential", expiry="2027", notes=None)
    same = SimpleNamespace(name="Credential", expiry="2027", notes=None)
    renewal = SimpleNamespace(name="Credential", expiry="2028", notes=None)
    details = SimpleNamespace(name="Credential", expiry="2027", notes="Evidence supplied")
    fields = ["name", "expiry", "notes"]
    assert record_key(first, fields) == record_key(same, fields)
    assert record_key(first, fields) != record_key(renewal, fields)
    assert record_key(first, fields) != record_key(details, fields)


async def test_exact_creation_lookup_scoped() -> None:
    from app.models.capability import PersonEducation
    from app.services.profile_deduplication import exact_record

    session = AsyncMock()
    existing = object()
    session.scalar.side_effect = [uuid.uuid4(), existing]
    org, person = uuid.uuid4(), uuid.uuid4()
    assert await exact_record(
        session, PersonEducation, org, person, {"degree_name": "MSc"},
    ) is existing
    query = session.scalar.call_args.args[0].compile()
    assert {"MSc", org, person} <= set(query.params.values())


async def test_merge_keeps_distinct_source_links_and_acceptance_history() -> None:
    from app.models.capability import PersonSkill
    from app.services.profile_deduplication import IGNORED, deduplicate_profiles

    org, person = uuid.uuid4(), uuid.uuid4()
    values = {
        column.name: None
        for column in PersonSkill.__table__.columns if column.name not in IGNORED
    }
    first = SimpleNamespace(id=uuid.uuid4(), person_id=person, **values)
    second = SimpleNamespace(id=uuid.uuid4(), person_id=person, **values)
    doc_a, doc_b = uuid.uuid4(), uuid.uuid4()
    original = SimpleNamespace(entity_id=first.id, document_id=doc_a)
    repeated = SimpleNamespace(entity_id=second.id, document_id=doc_a)
    new_source = SimpleNamespace(entity_id=second.id, document_id=doc_b)
    session = AsyncMock()
    session.scalars.side_effect = [
        [person], [first, second], [original, repeated, new_source], [], [], [], [],
    ]
    report = await deduplicate_profiles(session, org, apply=True)
    assert report["skill"] == 1
    assert new_source.entity_id == first.id
    assert original.entity_id == first.id
    assert session.delete.await_count == 2
    session.delete.assert_any_await(second)
    session.delete.assert_any_await(repeated)
    session.commit.assert_awaited_once()
    query = session.execute.call_args.args[0].compile()
    assert first.id in query.params.values()


async def test_preview_is_read_only() -> None:
    from app.models.capability import PersonSkill
    from app.services.profile_deduplication import IGNORED, deduplicate_profiles

    person = uuid.uuid4()
    values = {
        column.name: None
        for column in PersonSkill.__table__.columns if column.name not in IGNORED
    }
    first = SimpleNamespace(id=uuid.uuid4(), person_id=person, **values)
    second = SimpleNamespace(id=uuid.uuid4(), person_id=person, **values)
    session = AsyncMock()
    session.scalars.side_effect = [[person], [first, second], [], [], [], []]
    report = await deduplicate_profiles(session, uuid.uuid4(), apply=False)
    assert report["skill"] == 1
    session.delete.assert_not_awaited()
    session.commit.assert_not_awaited()
