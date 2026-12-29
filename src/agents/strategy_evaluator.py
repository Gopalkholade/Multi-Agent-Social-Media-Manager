"""Post analysis, strategy evaluation, adaptive adjustments, and re-implementation loop."""
from __future__ import annotations

import statistics
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.agents.social_formatter import analyze_formatting_metrics
from src.db.models import Campaign, PublishedPost, Tenant


def compute_weighted_engagement(metrics: dict[str, Any] | None) -> float:
    """Weighted engagement score favoring comments (2x) and shares (3x) for organic reach."""
    if not metrics:
        return 0.0
    impressions = int(metrics.get("impressions", 0) or 0)
    if impressions <= 0:
        return 0.0
    reactions = int(metrics.get("reactions", 0) or 0)
    comments = int(metrics.get("comments", 0) or 0)
    shares = int(metrics.get("shares", 0) or 0)
    return round((reactions + 2 * comments + 3 * shares) / impressions, 6)


DEFAULT_BEST_HOURS_UTC: dict[str, list[int]] = {
    "linkedin": [8, 13, 16],
    "x": [14, 17, 20],
    "facebook": [15, 18, 20],
}


def compute_best_posting_slots(posts: list[PublishedPost]) -> dict[str, dict[str, Any]]:
    """Compute highest-engagement UTC hour/weekday window per platform with proven defaults."""
    buckets: dict[str, dict[int, list[float]]] = {}
    for post in posts:
        latest = post.metrics_72h or post.metrics_24h
        if not latest or not post.published_at:
            continue
        hour = post.published_at.astimezone(UTC).hour
        rate = compute_weighted_engagement(latest)
        buckets.setdefault(post.platform, {}).setdefault(hour, []).append(rate)

    windows: dict[str, dict[str, Any]] = {}
    for plat, defaults in DEFAULT_BEST_HOURS_UTC.items():
        hour_map = buckets.get(plat) or {}
        if hour_map:
            ranked_hours = sorted(
                hour_map.items(),
                key=lambda kv: sum(kv[1]) / len(kv[1]),
                reverse=True,
            )
            best_hour = int(ranked_hours[0][0])
            source = "historical"
        else:
            best_hour = defaults[0]
            source = "benchmark_default"
        windows[plat] = {
            "best_hour_utc": best_hour,
            "alt_hours_utc": [h for h, _ in sorted(hour_map.items(), key=lambda kv: sum(kv[1]) / len(kv[1]), reverse=True)[:3]]
            if hour_map
            else defaults,
            "source": source,
        }
    return windows


def next_optimal_publish_time(
    posts: list[PublishedPost],
    platforms: list[str],
    *,
    now: datetime | None = None,
) -> datetime:
    """Return the next upcoming optimal UTC slot matching the primary target platform."""
    ref = now or datetime.now(UTC)
    windows = compute_best_posting_slots(posts)
    primary = (platforms[0] if platforms else "linkedin").lower()
    target_hour = int(windows.get(primary, {}).get("best_hour_utc", 13))
    candidate = ref.replace(hour=target_hour, minute=0, second=0, microsecond=0)
    if candidate <= ref + timedelta(minutes=15):
        candidate += timedelta(days=1)
    return candidate


def analyze_post_performance(
    post: PublishedPost,
    *,
    baseline_rate: float,
    has_visual: bool = False,
    angle_type: str | None = None,
) -> dict[str, Any]:
    """Produce a per-post engagement & formatting diagnosis."""
    latest = post.metrics_72h or post.metrics_24h
    weighted_rate = compute_weighted_engagement(latest)
    fmt = analyze_formatting_metrics(post.published_copy)

    if not latest:
        tier = "NO_METRICS"
    elif post.is_outlier_winner or (baseline_rate > 0 and weighted_rate >= 1.5 * baseline_rate):
        tier = "OUTLIER_WINNER"
    elif baseline_rate <= 0 or weighted_rate >= 0.8 * baseline_rate:
        tier = "ABOVE_AVERAGE"
    else:
        tier = "UNDERPERFORMING"

    diagnoses: list[str] = []
    if fmt["hook_length"] > 185:
        diagnoses.append("Shorten opening hook (<180 chars) before the mobile fold.")
    if not fmt["has_question_cta"]:
        diagnoses.append("Add a specific discussion CTA question to increase early comments.")
    if post.platform == "linkedin" and fmt["hashtag_count"] < 3:
        diagnoses.append("Add 3-5 niche hashtags at the footer for discovery reach.")
    elif fmt["hashtag_count"] > 6:
        diagnoses.append("Reduce hashtags to 3-5 niche tags to avoid reach throttling.")
    if not has_visual and post.format_type in ("post", "article", "page_post", "single_post"):
        diagnoses.append("Attach an editorial visual card or diagram image to boost feed dwell time.")
    if tier == "OUTLIER_WINNER":
        diagnoses.append("Winner pattern: remix across complementary formats (carousel/thread).")

    return {
        "post_id": str(post.post_id),
        "campaign_id": str(post.campaign_id),
        "platform": post.platform,
        "format_type": post.format_type,
        "angle_type": angle_type,
        "has_visual": has_visual,
        "performance_tier": tier,
        "weighted_engagement_rate": weighted_rate,
        "metrics": latest,
        "formatting": fmt,
        "diagnoses": diagnoses,
    }


async def evaluate_and_adjust_strategy(
    session: AsyncSession,
    tenant: Tenant,
    *,
    persist: bool = True,
) -> dict[str, Any]:
    """Analyze all published posts, compute format/visual lift, and persist strategy adjustments."""
    posts = list(
        (
            await session.execute(
                select(PublishedPost)
                .where(PublishedPost.tenant_id == tenant.tenant_id)
                .order_by(PublishedPost.published_at.desc())
                .limit(100)
            )
        )
        .scalars()
        .all()
    )

    campaign_ids = list({p.campaign_id for p in posts})
    campaigns_by_id: dict[UUID, Campaign] = {}
    if campaign_ids:
        camp_rows = (
            await session.execute(select(Campaign).where(Campaign.campaign_id.in_(campaign_ids)))
        ).scalars().all()
        campaigns_by_id = {c.campaign_id: c for c in camp_rows}

    synced_rates = [
        compute_weighted_engagement(p.metrics_72h or p.metrics_24h)
        for p in posts
        if (p.metrics_72h or p.metrics_24h) is not None
    ]
    baseline_rate = statistics.median(synced_rates) if synced_rates else 0.0

    analyses: list[dict[str, Any]] = []
    format_scores: dict[str, list[float]] = {}
    visual_scores: list[float] = []
    text_only_scores: list[float] = []
    cta_scores: list[float] = []
    no_cta_scores: list[float] = []

    for post in posts:
        camp = campaigns_by_id.get(post.campaign_id)
        draft_key = f"{post.platform}:{post.format_type}"
        draft_obj = (camp.drafts or {}).get(draft_key, {}) if camp else {}
        has_visual = bool(draft_obj.get("media_assets"))
        angle_type = (camp.selected_angle or {}).get("angle_type") if camp and camp.selected_angle else None

        analysis = analyze_post_performance(
            post,
            baseline_rate=baseline_rate,
            has_visual=has_visual,
            angle_type=angle_type,
        )
        analyses.append(analysis)

        if analysis["metrics"] is not None:
            rate = analysis["weighted_engagement_rate"]
            format_scores.setdefault(draft_key, []).append(rate)
            (visual_scores if has_visual else text_only_scores).append(rate)
            (cta_scores if analysis["formatting"]["has_question_cta"] else no_cta_scores).append(rate)

    ranked_formats = sorted(
        (
            {"format_key": k, "avg_weighted_rate": round(sum(vals) / len(vals), 6), "count": len(vals)}
            for k, vals in format_scores.items()
        ),
        key=lambda item: item["avg_weighted_rate"],
        reverse=True,
    )
    top_formats = [item["format_key"] for item in ranked_formats[:3]]

    avg_visual = (sum(visual_scores) / len(visual_scores)) if visual_scores else 0.0
    avg_text = (sum(text_only_scores) / len(text_only_scores)) if text_only_scores else 0.0
    visual_lift = round(avg_visual / avg_text, 2) if avg_text > 0 and avg_visual > 0 else 1.0

    avg_cta = (sum(cta_scores) / len(cta_scores)) if cta_scores else 0.0
    avg_no_cta = (sum(no_cta_scores) / len(no_cta_scores)) if no_cta_scores else 0.0

    outlier_count = sum(1 for a in analyses if a["performance_tier"] == "OUTLIER_WINNER")
    under_count = sum(1 for a in analyses if a["performance_tier"] == "UNDERPERFORMING")

    guidance_parts: list[str] = []
    if top_formats:
        guidance_parts.append(f"Double down on top-performing formats: {', '.join(top_formats)}.")
    if visual_lift > 1.05 or not posts:
        guidance_parts.append("Always attach a high-contrast editorial visual card or diagram.")
    if avg_cta >= avg_no_cta:
        guidance_parts.append("Close every post with an open-ended question CTA to boost comments (2x weight).")
    if under_count > 0:
        guidance_parts.append(
            f"Shift {under_count} underperforming topic(s) to sharper contrarian hooks (<180 chars) and 3-5 niche hashtags."
        )
    if not guidance_parts:
        guidance_parts.append(
            "Baseline phase: keep 1-2 line hooks before the fold, mobile whitespace, 3-5 niche hashtags, question CTA, and an editorial image per post."
        )

    best_windows = compute_best_posting_slots(posts)

    adjusted_strategy = {
        "updated_at": datetime.now(UTC).isoformat(),
        "baseline_weighted_rate": round(baseline_rate, 6),
        "visual_lift_multiplier": visual_lift,
        "top_performing_formats": top_formats,
        "ranked_formats": ranked_formats,
        "best_posting_windows": best_windows,
        "recommended_hashtags": {"linkedin": "3-5", "facebook": "2-3", "x": "1-2"},
        "formatter_guidance": " ".join(guidance_parts),
        "creator_guidance": (
            "Lead with a <180-char mobile hook, short indented bullets (→), clean double-line spacing, "
            "1-3 functional emojis, 3-5 footer hashtags on LinkedIn, and a question CTA. Always attach an editorial visual."
        ),
        "summary": guidance_parts[0],
    }

    if persist:
        domain = dict(tenant.domain_profile or {})
        domain["adaptive_strategy"] = adjusted_strategy
        tenant.domain_profile = domain
        await session.commit()
        await session.refresh(tenant)

    return {
        "tenant_id": str(tenant.tenant_id),
        "total_posts": len(posts),
        "synced_posts": len(synced_rates),
        "outlier_count": outlier_count,
        "underperforming_count": under_count,
        "post_analyses": analyses,
        "adjusted_strategy": adjusted_strategy,
    }


async def create_reimplemented_campaign(
    session: AsyncSession,
    tenant: Tenant,
    post: PublishedPost,
    *,
    mode: str = "auto",
) -> Campaign:
    """Spawn a new Campaign that either remixes an outlier winner or re-implements a weak post."""
    # Ensure adaptive strategy is fresh before spawning the new campaign
    await evaluate_and_adjust_strategy(session, tenant, persist=True)

    source_camp = await session.get(Campaign, post.campaign_id)
    effective_mode = mode
    if effective_mode == "auto":
        effective_mode = "remix_winner" if post.is_outlier_winner else "reimplement_underperformer"

    base_seed = source_camp.raw_seed if source_camp else post.published_copy[:140]
    if effective_mode == "remix_winner":
        new_seed = (
            f"Winner Expansion ({post.platform}): Deepen & expand the proven winning thesis — {base_seed}"
        )
        if post.platform == "linkedin" and post.format_type == "post":
            targets = [
                {"platform": "linkedin", "format_type": "carousel", "first_comment_link": False},
                {"platform": "x", "format_type": "thread", "first_comment_link": False},
            ]
        else:
            targets = (
                list(source_camp.selected_targets)
                if source_camp and source_camp.selected_targets
                else [{"platform": post.platform, "format_type": post.format_type, "first_comment_link": post.platform == "facebook"}]
            )
    else:
        new_seed = (
            f"Strategy Re-implementation: Stronger <180-char contrarian hook, editorial image, "
            f"mobile indentation & CTA for: {base_seed}"
        )
        targets = (
            list(source_camp.selected_targets)
            if source_camp and source_camp.selected_targets
            else [{"platform": post.platform, "format_type": post.format_type, "first_comment_link": post.platform == "facebook"}]
        )

    campaign = Campaign(
        tenant_id=tenant.tenant_id,
        raw_seed=new_seed,
        quality_boost=source_camp.quality_boost if source_camp else False,
        selected_targets=targets,
        attached_artifact_ids=list(source_camp.attached_artifact_ids or []) if source_camp else [],
        status="RUNNING",
    )
    session.add(campaign)
    await session.commit()
    await session.refresh(campaign)
    return campaign
