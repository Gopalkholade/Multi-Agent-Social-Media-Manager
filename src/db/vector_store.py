"""pgvector queries for proof retrieval, 60-day deduplication, and winning patterns."""
from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import get_settings
from src.db.models import ProofArtifact, PublishedPost

_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
        "not", "you", "your", "how", "why", "what", "when", "where", "which", "about",
        "into", "can", "will", "just", "than", "then", "them", "they", "have", "has",
    }
)


def _meaningful_terms(text: str) -> set[str]:
    tokens = {re.sub(r"[^a-z0-9]+", "", w.lower()) for w in text.split()}
    return {t for t in tokens if len(t) >= 3 and t not in _STOPWORDS}


def _artifact_is_relevant(
    artifact: ProofArtifact,
    similarity: float,
    query_text: str,
    min_similarity: float,
) -> bool:
    if similarity >= min_similarity:
        return True
    terms = _meaningful_terms(query_text)
    if not terms:
        return False
    haystack = f"{artifact.title} {artifact.content_text}".lower()
    return any(term in haystack for term in terms)


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute cosine similarity between two equal-length vectors."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


@dataclass
class DeduplicationResult:
    is_duplicate: bool
    max_similarity: float
    matched_post_id: str | None = None
    matched_copy: str | None = None


async def search_proof_artifacts(
    session: AsyncSession,
    tenant_id: UUID,
    query_embedding: list[float] | None = None,
    query_text: str = "",
    limit: int = 5,
    min_similarity: float = 0.45,
) -> list[ProofArtifact]:
    """Retrieve tenant-isolated, topic-relevant proof artifacts via pgvector or cosine fallback."""
    dialect_name = session.bind.dialect.name if session.bind is not None else "sqlite"

    if dialect_name == "postgresql" and query_embedding is not None:
        distance_expr = ProofArtifact.embedding.cosine_distance(query_embedding)
        stmt = (
            select(ProofArtifact, distance_expr.label("distance"))
            .where(
                ProofArtifact.tenant_id == tenant_id,
                ProofArtifact.embedding.is_not(None),
            )
            .order_by(distance_expr)
            .limit(max(limit * 3, 15))
        )
        result = await session.execute(stmt)
        matched: list[ProofArtifact] = []
        for art, dist in result.all():
            sim = 1.0 - float(dist) if dist is not None else 0.0
            if _artifact_is_relevant(art, sim, query_text, min_similarity):
                matched.append(art)
                if len(matched) >= limit:
                    break
        return matched

    stmt = select(ProofArtifact).where(ProofArtifact.tenant_id == tenant_id)
    result = await session.execute(stmt)
    artifacts = list(result.scalars().all())

    if query_embedding:
        scored = [
            (
                cosine_similarity(query_embedding, art.embedding)
                if art.embedding
                else 0.0,
                art,
            )
            for art in artifacts
        ]
        scored.sort(key=lambda pair: pair[0], reverse=True)
        filtered = [
            art
            for sim, art in scored
            if _artifact_is_relevant(art, sim, query_text, min_similarity)
        ]
        return filtered[:limit]

    if query_text:
        terms = _meaningful_terms(query_text)
        if not terms:
            return []
        scored_text = []
        for art in artifacts:
            haystack = f"{art.title} {art.content_text}".lower()
            hits = sum(1 for term in terms if term in haystack)
            if hits > 0:
                scored_text.append((hits, art))
        scored_text.sort(key=lambda pair: pair[0], reverse=True)
        return [art for _, art in scored_text[:limit]]

    return artifacts[:limit]


async def check_semantic_deduplication(
    session: AsyncSession,
    tenant_id: UUID,
    thesis_embedding: list[float],
    lookback_days: int | None = None,
    threshold: float | None = None,
) -> DeduplicationResult:
    """Check if proposed thesis overlaps published posts in the last 60 days (> 0.82)."""
    settings = get_settings()
    lookback = lookback_days if lookback_days is not None else settings.dedup_lookback_days
    sim_threshold = threshold if threshold is not None else settings.dedup_similarity_threshold
    cutoff = datetime.now(UTC) - timedelta(days=lookback)

    dialect_name = session.bind.dialect.name if session.bind is not None else "sqlite"

    if dialect_name == "postgresql":
        distance_expr = PublishedPost.content_embedding.cosine_distance(thesis_embedding)
        stmt = (
            select(PublishedPost, (1.0 - distance_expr).label("similarity"))
            .where(
                PublishedPost.tenant_id == tenant_id,
                PublishedPost.published_at >= cutoff,
                PublishedPost.content_embedding.is_not(None),
            )
            .order_by(distance_expr)
            .limit(1)
        )
        row = (await session.execute(stmt)).first()
        if not row:
            return DeduplicationResult(is_duplicate=False, max_similarity=0.0)
        post, similarity = row
        sim_val = float(similarity or 0.0)
        return DeduplicationResult(
            is_duplicate=sim_val > sim_threshold,
            max_similarity=round(sim_val, 4),
            matched_post_id=str(post.post_id),
            matched_copy=post.published_copy,
        )

    stmt = select(PublishedPost).where(
        PublishedPost.tenant_id == tenant_id,
        PublishedPost.published_at >= cutoff,
    )
    posts = list((await session.execute(stmt)).scalars().all())
    best_sim = 0.0
    best_post: PublishedPost | None = None
    for post in posts:
        if not post.content_embedding:
            continue
        sim = cosine_similarity(thesis_embedding, post.content_embedding)
        if sim > best_sim:
            best_sim = sim
            best_post = post

    return DeduplicationResult(
        is_duplicate=best_sim > sim_threshold,
        max_similarity=round(best_sim, 4),
        matched_post_id=str(best_post.post_id) if best_post else None,
        matched_copy=best_post.published_copy if best_post else None,
    )


async def get_winning_patterns(
    session: AsyncSession,
    tenant_id: UUID,
    platform: str | None = None,
    limit: int = 5,
) -> list[PublishedPost]:
    """Fetch outlier winning posts (is_outlier_winner = True) for Formatter Agent templates."""
    stmt = select(PublishedPost).where(
        PublishedPost.tenant_id == tenant_id,
        PublishedPost.is_outlier_winner.is_(True),
    )
    if platform:
        stmt = stmt.where(PublishedPost.platform == platform)
    stmt = stmt.order_by(PublishedPost.published_at.desc()).limit(limit)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_weekly_platform_counts(
    session: AsyncSession,
    tenant_id: UUID,
    days: int = 7,
) -> dict[str, int]:
    """Return count of published posts per platform for the tenant in the last N days."""
    cutoff = datetime.now(UTC) - timedelta(days=days)
    stmt = (
        select(PublishedPost.platform, func.count(PublishedPost.post_id))
        .where(
            PublishedPost.tenant_id == tenant_id,
            PublishedPost.published_at >= cutoff,
        )
        .group_by(PublishedPost.platform)
    )
    rows = (await session.execute(stmt)).all()
    return {str(platform): int(count) for platform, count in rows}
