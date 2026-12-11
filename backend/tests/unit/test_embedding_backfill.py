from app.core.opportunity_config import OpportunityIntelligenceSettings
from app.workers.embedding_backfill import backfill_delay, failure_cooldown


def test_backfill_is_rate_bounded_and_backs_off_on_errors() -> None:
    assert backfill_delay(60, 0, 21600) == 60
    assert backfill_delay(60, 1, 21600) == 600
    assert backfill_delay(60, 9, 21600) == 21600


def test_backfill_only_runs_when_shadow_enabled_and_paid_provider_opted_in() -> None:
    disabled = OpportunityIntelligenceSettings(rag_shadow_enabled=False)
    assert not disabled.independent_backfill_enabled
    assert OpportunityIntelligenceSettings(rag_shadow_enabled=True).independent_backfill_enabled
    assert not OpportunityIntelligenceSettings(
        rag_shadow_enabled=True, rag_embedding_provider="openai",
    ).independent_backfill_enabled
    assert OpportunityIntelligenceSettings(
        rag_shadow_enabled=True, rag_embedding_provider="openai",
        rag_backfill_allow_paid_provider=True,
    ).independent_backfill_enabled


def test_daily_embedding_quota_honors_longer_provider_cooldown() -> None:
    config = OpportunityIntelligenceSettings()
    reason, delay = failure_cooldown(config, 1, RuntimeError("requests per day exceeded"))
    assert reason == "daily_quota"
    assert delay >= 21600
