from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class OpportunityIntelligenceSettings(BaseSettings):
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-sonnet-4-20250514"
    anthropic_api_url: str = "https://api.anthropic.com/v1/messages"
    anthropic_version: str = "2023-06-01"
    anthropic_max_tokens: int = Field(
        default=8192,
        ge=1024,
        le=64_000,
    )

    opportunity_fetch_timeout_seconds: float = Field(
        default=30.0,
        ge=5.0,
        le=120.0,
    )
    opportunity_max_source_characters: int = Field(
        default=2_000_000,
        ge=10_000,
        le=5_000_000,
    )
    opportunity_max_source_bytes: int = Field(
        default=250 * 1024 * 1024,
        ge=1_000_000,
        le=500 * 1024 * 1024,
    )
    opportunity_analysis_chunk_characters: int = Field(
        default=5_000,
        ge=3_000,
        le=200_000,
    )
    opportunity_analysis_chunk_overlap: int = Field(
        default=500,
        ge=0,
        le=25_000,
    )
    opportunity_source_storage_root: Path = Path("storage/opportunity_sources")
    opportunity_max_candidates_per_role: int = Field(
        default=200,
        ge=5,
        le=500,
    )
    # Phase 1 RAG is shadow-only; old rankings remain authoritative.
    rag_shadow_enabled: bool = False
    rag_embedding_api_key: str | None = None
    rag_embedding_provider: Literal["gemini", "openai", "self_hosted"] = "gemini"
    rag_embedding_service_url: str | None = None
    rag_embedding_model: str = "gemini-embedding-001"
    rag_shadow_limit: int = Field(default=100, ge=10, le=500)
    rag_embedding_batch_size: int = Field(default=8, ge=1, le=100)
    rag_embedding_max_batches_per_analysis: int = Field(default=2, ge=0, le=100)
    rag_sync_interval_seconds: int = Field(default=300, ge=60, le=3600)
    rag_maintenance_enabled: bool = False
    rag_backfill_enabled: bool = True
    rag_backfill_allow_paid_provider: bool = False
    rag_backfill_batch_size: int = Field(default=32, ge=1, le=100)
    rag_backfill_interval_seconds: int = Field(default=60, ge=30, le=3600)
    rag_backfill_max_cooldown_seconds: int = Field(default=21600, ge=600, le=86400)

    @property
    def independent_backfill_enabled(self) -> bool:
        return self.rag_shadow_enabled and self.rag_backfill_enabled and (
            self.rag_embedding_provider in {"gemini", "self_hosted"}
            or self.rag_backfill_allow_paid_provider
        )

    opportunity_default_team_options: int = Field(
        default=3,
        ge=1,
        le=10,
    )

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_opportunity_intelligence_settings() -> OpportunityIntelligenceSettings:
    return OpportunityIntelligenceSettings()
