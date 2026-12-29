"""Adapter registry resolving tier_config, BYOK keys, and quality_boost."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.core.config import ServiceTier, get_settings
from src.core.finops import FinOpsTracker
from src.core.security import decrypt_byok_keys
from src.providers.image_provider import (
    FluxImageAdapter,
    ImageGenerator,
    WebSearchImageAdapter,
)
from src.providers.llm_provider import LiteLLMProvider, LLMProvider
from src.providers.search_provider import (
    DuckDuckGoAdapter,
    FirecrawlAdapter,
    SearchProvider,
    TavilySearchAdapter,
)
from src.providers.video_provider import (
    FFmpegLocalAdapter,
    ProVideoAdapter,
    StudioVideoAdapter,
    VideoEngine,
)


@dataclass
class ProviderBundle:
    effective_tier: ServiceTier
    llm: LLMProvider
    search: SearchProvider
    image: ImageGenerator
    video: VideoEngine
    finops: FinOpsTracker


class ProviderRegistry:
    """Resolves runtime adapters from tenant tier_config, BYOK secrets, and quality_boost."""

    @classmethod
    def resolve(
        cls,
        *,
        service_tier: str,
        tier_config: dict[str, Any] | None = None,
        encrypted_byok_keys: dict[str, str] | None = None,
        monthly_budget_usd: float = 5.0,
        current_month_spend_usd: float = 0.0,
        quality_boost: bool = False,
        decrypted_byok_keys: dict[str, str] | None = None,
    ) -> ProviderBundle:
        settings = get_settings()
        base_tier = ServiceTier(service_tier.upper())
        effective_tier = (
            ServiceTier.PRO
            if quality_boost and base_tier == ServiceTier.LEAN
            else base_tier
        )
        cfg = tier_config or {}
        byok = (
            decrypted_byok_keys
            if decrypted_byok_keys is not None
            else decrypt_byok_keys(encrypted_byok_keys)
        )

        finops = FinOpsTracker.for_campaign(
            tenant_monthly_budget_usd=monthly_budget_usd,
            tenant_current_month_spend_usd=current_month_spend_usd,
            quality_boost=quality_boost,
            has_byok=bool(byok),
        )

        llm = LiteLLMProvider(
            tier=effective_tier,
            finops=finops,
            tier_config=cfg,
            byok_keys=byok,
        )

        # Search adapter
        tavily_key = byok.get("tavily") or settings.tavily_api_key
        firecrawl_key = byok.get("firecrawl") or settings.firecrawl_api_key
        if effective_tier == ServiceTier.STUDIO:
            search: SearchProvider = FirecrawlAdapter(firecrawl_key, tavily_key)
        elif effective_tier == ServiceTier.PRO:
            search = TavilySearchAdapter(tavily_key)
        else:
            search = DuckDuckGoAdapter()

        # Image adapter (LEAN searches free web images with Playwright fallback; PRO/STUDIO uses Flux)
        fal_key = byok.get("fal") or settings.fal_key
        pexels_key = byok.get("pexels") or settings.pexels_api_key
        if effective_tier in (ServiceTier.PRO, ServiceTier.STUDIO):
            image: ImageGenerator = FluxImageAdapter(fal_key)
        else:
            image = WebSearchImageAdapter(pexels_key)

        # Video adapter
        elevenlabs_key = byok.get("elevenlabs") or settings.elevenlabs_api_key
        if effective_tier == ServiceTier.STUDIO:
            video: VideoEngine = StudioVideoAdapter(elevenlabs_key, pexels_key)
        elif effective_tier == ServiceTier.PRO:
            video = ProVideoAdapter(elevenlabs_key, pexels_key)
        else:
            video = FFmpegLocalAdapter(pexels_key)

        return ProviderBundle(
            effective_tier=effective_tier,
            llm=llm,
            search=search,
            image=image,
            video=video,
            finops=finops,
        )
