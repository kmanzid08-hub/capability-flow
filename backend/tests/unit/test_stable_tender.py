import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.services.matching_semantics import semantic_strength
from app.services.opportunities import staffing_terms
from app.services.requirement_extraction import GeminiRequirementExtractor


def test_domain_terms() -> None:
    assert semantic_strength("Prepared ESIA", "environmental and social impact assessment") >= .9
    assert semantic_strength("Prepared ESIA", "environmental and social safeguards") < .8
    assert semantic_strength("NPV", "net present value") >= .9
    assert semantic_strength("management", "environmental and social management plan") < .8


def test_changed_terms() -> None:
    item = {"importance": "mandatory", "minimum_years": 7, "values": ["a", "b"]}

    def terms(**changes: object) -> dict[str, list[str]]:
        return staffing_terms({"team_requirements": [{**item, **changes}]})

    assert terms() == terms(values=["b", "a"])
    assert terms() != terms(minimum_years=10)
    assert terms() != terms(importance="preferred")
    assert terms() != staffing_terms({})


async def test_ordered_checkpoints() -> None:
    fake = MagicMock()
    fake.opportunity_settings.opportunity_max_source_characters = 1000
    fake.app_settings = SimpleNamespace(gemini_api_key="mock")
    fake._chunk_source.return_value = ["a", "b", "c", "d"]
    started: list[int] = []
    saved: list[int] = []

    async def extract(text: str, *, chunk_index: int, chunk_count: int) -> list[str]:
        started.append(chunk_index)
        await asyncio.sleep(0)
        if chunk_index == 1:
            assert started == [1, 3]
        return [text]

    async def save(index: int, parts: object) -> None:
        saved.append(index)

    fake._extract_with_adaptive_split = extract
    await GeminiRequirementExtractor.extract(
        fake, "source", completed_chunks={2: [MagicMock()]}, on_chunk_completed=save,
    )
    assert saved == [1, 3, 4]
    assert fake._merge_results.call_args.args[0][2:] == ["c", "d"]
