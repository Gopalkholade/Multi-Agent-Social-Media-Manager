"""Proactive Trend-Watcher Agent: discovers fresh non-duplicate topic seeds from RSS/HN/Web."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Tenant
from src.db.vector_store import check_semantic_deduplication
from src.providers.registry import ProviderBundle


async def scan_trends_for_tenant(
    session: AsyncSession,
    tenant: Tenant,
    providers: ProviderBundle,
    *,
    max_suggestions: int = 5,
) -> list[dict[str, Any]]:
    """Query configured feeds/search, filter out 60d duplicates, and return campaign proposals."""
    domain = dict(tenant.domain_profile or {})
    vertical = str(domain.get("vertical") or tenant.name or "technology").strip()
    keywords = domain.get("keywords") or []
    rss_feeds = domain.get("rss_feeds") or []

    query = f"{vertical} {' '.join(str(k) for k in keywords[:3])}".strip()
    raw_results = await providers.search.search(query, max_results=10, rss_feeds=rss_feeds)

    suggestions: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for item in raw_results:
        if not item.title or item.url in seen_urls:
            continue
        seen_urls.add(item.url)
        try:
            emb = await providers.llm.embed(f"{item.title} {item.snippet[:200]}")
            dedup = await check_semantic_deduplication(
                session=session,
                tenant_id=UUID(str(tenant.tenant_id)),
                thesis_embedding=emb,
            )
            if dedup.is_duplicate:
                continue
        except Exception:
            pass

        suggestions.append(
            {
                "title": item.title[:140],
                "url": item.url,
                "source_type": item.source_type,
                "summary": item.snippet[:240],
                "suggested_seed": f"{item.title} — breakdown & practical takeaways ({item.url})",
                "discovered_at": datetime.now(UTC).isoformat(),
            }
        )
        if len(suggestions) >= max_suggestions:
            break

    domain["trend_suggestions"] = suggestions
    domain["trends_updated_at"] = datetime.now(UTC).isoformat()
    tenant.domain_profile = domain
    await session.commit()
    await session.refresh(tenant)
    return suggestions
