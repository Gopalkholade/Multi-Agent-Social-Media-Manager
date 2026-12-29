"""Shared pytest fixtures for async SQLAlchemy SQLite tests and fake providers."""
from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.core.config import ServiceTier
from src.core.finops import FinOpsTracker
from src.db.models import Base, Tenant
from src.providers.image_provider import ImageGenerator, ImageResult
from src.providers.llm_provider import LLMProvider, LLMResponse, deterministic_hash_embedding
from src.providers.registry import ProviderBundle
from src.providers.search_provider import SearchProvider, SearchResult
from src.providers.video_provider import VideoEngine, VideoResult


class FakeLLMProvider(LLMProvider):
    def __init__(self, responses_by_agent: dict[str, list[str]] | None = None) -> None:
        self.responses_by_agent = responses_by_agent or {}
        self.calls: list[str] = []

    async def generate(
        self,
        agent_name: str,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.3,
        max_tokens: int = 2000,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResponse:
        self.calls.append(agent_name)
        queue = self.responses_by_agent.get(agent_name, [])
        content = queue.pop(0) if queue else "{}"
        return LLMResponse(content=content, model="fake-model", usd_cost=0.001)

    async def embed(self, text: str) -> list[float]:
        return deterministic_hash_embedding(text)


class FakeSearchProvider(SearchProvider):
    def __init__(self, results: list[SearchResult] | None = None) -> None:
        self.results = results or [
            SearchResult(
                title="Benchmark Report 2026",
                url="https://example.com/benchmark-2026",
                snippet="Pgvector with HNSW reduced p95 query latency by 42% at 10M vectors.",
                source_type="duckduckgo",
            )
        ]

    async def search(
        self,
        query: str,
        *,
        max_results: int = 8,
        rss_feeds: list[str] | None = None,
    ) -> list[SearchResult]:
        return self.results[:max_results]


class FakeImageGenerator(ImageGenerator):
    async def render_diagram(self, title: str, mermaid_code: str, output_dir: Path) -> ImageResult:
        output_dir.mkdir(parents=True, exist_ok=True)
        p = output_dir / "diagram.png"
        p.write_bytes(b"png")
        return ImageResult(file_path=str(p), format_type="png", mime_type="image/png")

    async def render_carousel(self, title: str, slides: list[str], output_dir: Path) -> ImageResult:
        output_dir.mkdir(parents=True, exist_ok=True)
        p = output_dir / "carousel.pdf"
        p.write_bytes(b"%PDF-1.4 fake")
        return ImageResult(file_path=str(p), format_type="pdf", mime_type="application/pdf")

    async def generate_editorial_image(self, prompt: str, output_dir: Path) -> ImageResult:
        return await self.render_diagram("Editorial", prompt, output_dir)


class FakeVideoEngine(VideoEngine):
    async def render_reel(
        self,
        voiceover_script: str,
        visual_query: str,
        output_dir: Path,
    ) -> VideoResult:
        output_dir.mkdir(parents=True, exist_ok=True)
        p = output_dir / "reel.mp4"
        p.write_bytes(b"mp4bytes")
        return VideoResult(file_path=str(p), duration_seconds=25.0)


def make_fake_providers(
    responses_by_agent: dict[str, list[str]] | None = None,
    search_results: list[SearchResult] | None = None,
) -> ProviderBundle:
    finops = FinOpsTracker.for_campaign(
        tenant_monthly_budget_usd=5.0,
        tenant_current_month_spend_usd=0.0,
    )
    return ProviderBundle(
        effective_tier=ServiceTier.LEAN,
        llm=FakeLLMProvider(responses_by_agent),
        search=FakeSearchProvider(search_results),
        image=FakeImageGenerator(),
        video=FakeVideoEngine(),
        finops=finops,
    )


@pytest_asyncio.fixture(autouse=True)
def _isolate_test_assets_dir(tmp_path_factory, monkeypatch):
    """Isolate asset paths and provide a test-scoped shared Redis replay store mock."""
    import time

    import redis.asyncio as aioredis

    from src.core.config import get_settings

    replay_store: dict[str, float] = {}
    rate_limit_store: dict[str, tuple[int, float]] = {}

    class _FakeReplayRedis:
        async def set(self, key: str, value: str, ex: int = 900, nx: bool = False) -> bool:
            now = time.monotonic()
            exp = replay_store.get(key)
            if nx and exp is not None and exp > now:
                return False
            replay_store[key] = now + max(1, int(ex))
            return True

        async def eval(self, script: str, numkeys: int, key: str, ttl: int) -> int:
            now = time.monotonic()
            count, expires_at = rate_limit_store.get(key, (0, 0.0))
            if expires_at <= now:
                count, expires_at = 0, now + max(1, int(ttl))
            count += 1
            rate_limit_store[key] = (count, expires_at)
            return count

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(aioredis, "from_url", lambda *args, **kwargs: _FakeReplayRedis())
    settings = get_settings()
    monkeypatch.setattr(settings, "local_assets_dir", str(tmp_path_factory.mktemp("test_assets")))
    monkeypatch.setattr(settings, "app_env", "development")
    monkeypatch.setattr(settings, "api_host", "127.0.0.1")
    monkeypatch.setattr(settings, "api_key", "")
    monkeypatch.setattr(settings, "rate_limit_rpm", 10_000)


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def sample_tenant(db_session: AsyncSession) -> Tenant:
    tenant = Tenant(
        tenant_id=uuid4(),
        name="Creator Workspace #1",
        service_tier="LEAN",
        workspace_mode="HITL_APPROVAL",
        domain_profile={"archetype": "solo_creator", "vertical": "tech"},
        style_dna={
            "few_shot_samples": ["Direct, empirical engineering notes."],
            "forbidden_phrases": ["game-changer", "delve into"],
        },
        compliance_profile={
            "jurisdiction": "IN",
            "regulated_vertical": "tech",
            "verified_credentials": {"is_verified": False},
        },
    )
    db_session.add(tenant)
    await db_session.commit()
    await db_session.refresh(tenant)
    return tenant
