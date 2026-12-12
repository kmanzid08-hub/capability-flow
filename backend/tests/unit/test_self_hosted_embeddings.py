from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.opportunity_config import OpportunityIntelligenceSettings
from app.services.consultant_retrieval import ConsultantEvidenceRetriever


def test_self_hosted_backfill_does_not_need_paid_provider_opt_in() -> None:
    config = OpportunityIntelligenceSettings(
        rag_shadow_enabled=True,
        rag_embedding_provider="self_hosted",
        rag_backfill_allow_paid_provider=False,
    )
    assert config.independent_backfill_enabled


@pytest.mark.asyncio
async def test_self_hosted_embedding_model_guard() -> None:
    model = "intfloat/multilingual-e5-small:onnx-mean-normalized-v1"
    response = MagicMock()
    response.json.return_value = {"model": model, "embeddings": [[1.0] + [0.0] * 1535]}
    client = AsyncMock()
    client.post.return_value = response
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=None)
    module = "app.services.consultant_retrieval"
    with (
        patch(module + ".httpx.AsyncClient", return_value=context),
        patch(
            module + ".get_opportunity_intelligence_settings",
            return_value=OpportunityIntelligenceSettings(
                rag_embedding_service_url="https://embedding.example",
            ),
        ),
    ):
        result = await ConsultantEvidenceRetriever._embeddings(
            ["audit"], api_key="test", provider="self_hosted",
            model=model, task="RETRIEVAL_QUERY",
        )
        assert len(result[0]) == 1536
        client.post.assert_awaited_once_with(
            "https://embedding.example/embed",
            headers={"Authorization": "Bearer test"},
            json={"model": model, "input": ["audit"], "task": "RETRIEVAL_QUERY"},
        )
        response.json.return_value = {"model": "wrong", "embeddings": result}
        with pytest.raises(ValueError, match="model mismatch"):
            await ConsultantEvidenceRetriever._embeddings(
                ["audit"], api_key="test", provider="self_hosted",
                model=model, task="RETRIEVAL_QUERY",
            )
