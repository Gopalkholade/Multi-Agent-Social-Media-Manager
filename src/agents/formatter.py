"""Formatter / Strategist Agent: 60-day deduplication, auto-target selection, and blueprints."""
from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.agents.json_utils import parse_json_object
from src.agents.state import CampaignState, PlatformTarget, SelectedAngle
from src.core.config import WorkspaceMode
from src.db.vector_store import (
    check_semantic_deduplication,
    get_weekly_platform_counts,
    get_winning_patterns,
)
from src.providers.registry import ProviderBundle


def _default_targets_from_domain(domain_profile: dict[str, Any], evidence_count: int) -> list[dict[str, Any]]:
    """Auto-select optimal platform/format targets when user omits selected_targets."""
    rules = domain_profile.get("platform_rules", {})
    if isinstance(rules, dict) and rules.get("default_targets"):
        return [
            PlatformTarget.model_validate(t).model_dump()
            for t in rules["default_targets"]
        ]

    archetype = domain_profile.get("archetype", "solo_creator")
    if archetype == "b2b_saas":
        targets = [
            PlatformTarget(platform="linkedin", format_type="carousel" if evidence_count >= 3 else "post"),
            PlatformTarget(platform="x", format_type="thread" if evidence_count >= 3 else "single_post"),
        ]
    elif archetype == "b2c_local":
        targets = [
            PlatformTarget(platform="facebook", format_type="page_post", first_comment_link=True),
            PlatformTarget(platform="facebook", format_type="reel", first_comment_link=True),
        ]
    else:
        targets = [
            PlatformTarget(platform="linkedin", format_type="post"),
            PlatformTarget(platform="x", format_type="thread" if evidence_count >= 3 else "single_post"),
            PlatformTarget(platform="facebook", format_type="page_post", first_comment_link=True),
        ]
    return [t.model_dump() for t in targets]


async def run_formatter(
    state: CampaignState,
    providers: ProviderBundle,
    session: AsyncSession,
) -> dict[str, Any]:
    """Check 60-day semantic deduplication (>0.82 triggers pivot), resolve targets, and output angle."""
    tenant_id = UUID(state["tenant_id"])
    raw_seed = state["raw_seed"]
    domain_profile = state.get("domain_profile", {})
    evidence_ledger = state.get("evidence_ledger", [])

    # 1. Semantic deduplication against published_posts (last 60 days)
    thesis_embedding = await providers.llm.embed(raw_seed)
    dedup = await check_semantic_deduplication(
        session=session,
        tenant_id=tenant_id,
        thesis_embedding=thesis_embedding,
    )

    # 2. Retrieve outlier winning templates (is_outlier_winner = True)
    winners = await get_winning_patterns(session=session, tenant_id=tenant_id, limit=3)
    winner_snippets = [
        f"[{w.platform}/{w.format_type}] {w.published_copy[:250]}" for w in winners
    ]

    # 3. Target resolution (manual or AI auto-select with weekly cadence quotas & OAuth filter)
    selected_targets = state.get("selected_targets") or []
    if not selected_targets:
        candidates = _default_targets_from_domain(domain_profile, len(evidence_ledger))
        weekly_counts = await get_weekly_platform_counts(session, tenant_id)
        weekly_quotas = (
            domain_profile.get("platform_rules", {}).get("weekly_quotas", {})
            if isinstance(domain_profile.get("platform_rules"), dict)
            else {}
        )
        available_platforms = set(state.get("available_platforms") or [])
        is_live = state.get("workspace_mode") != WorkspaceMode.DRY_RUN.value

        filtered = []
        for target in candidates:
            plat = target["platform"]
            if is_live and available_platforms and plat not in available_platforms:
                continue
            quota = weekly_quotas.get(plat)
            if quota is not None and weekly_counts.get(plat, 0) >= int(quota):
                continue
            filtered.append(target)

        selected_targets = filtered or candidates[:1]

    pivot_instruction = ""
    if dedup.is_duplicate:
        pivot_instruction = (
            f"IMPORTANT: Proposed seed has cosine similarity {dedup.max_similarity:.2f} (> 0.82) "
            f"with a post published in the last 60 days: '{(dedup.matched_copy or '')[:200]}'. "
            "You MUST pivot to a fresh contrarian angle or narrow technical sub-topic."
        )

    evidence_summary = "\n".join(
        f"- {item['claim_id']}: {item['statement']}" for item in evidence_ledger
    )
    target_names = [f"{t['platform']}:{t['format_type']}" for t in selected_targets]
    adaptive = domain_profile.get("adaptive_strategy") or {}
    adaptive_block = (
        f"Adaptive Strategy Guidance: {adaptive.get('formatter_guidance', '')} "
        f"Top Performing Formats: {adaptive.get('top_performing_formats', [])}\n"
        if isinstance(adaptive, dict) and adaptive
        else ""
    )

    system_prompt = (
        "You are the Formatter / Strategist Agent. Output a high-signal editorial angle, "
        "structural blueprints per selected platform, and exactly 2 distinct concrete hook variants per platform "
        "(lead with numbers/tradeoffs under 180 chars before the fold; never use clickbait like 'Discover how', 'Unlock', or 'Revolutionize'). "
        'Return JSON: {"thesis": "...", "angle_type": "contrarian|teardown|case_study|news_synthesis", '
        '"hook_variants": {"linkedin": ["hook1", "hook2"], ...}, "blueprints": {"linkedin": "outline...", ...}}'
    )
    user_prompt = (
        f"Seed: {raw_seed}\n"
        f"Archetype: {domain_profile.get('archetype', 'solo_creator')}\n"
        f"Targets: {target_names}\n"
        f"Verified Evidence:\n{evidence_summary}\n"
        f"Winning Past Templates:\n{winner_snippets}\n"
        f"{adaptive_block}"
        f"{pivot_instruction}"
    )

    response = await providers.llm.generate("formatter", system_prompt, user_prompt, temperature=0.4)
    parsed = parse_json_object(response.content)

    # Ensure 2 hooks and blueprint exist for every selected target platform
    hook_variants: dict[str, list[str]] = {}
    blueprints: dict[str, str] = {}
    raw_hooks = parsed.get("hook_variants", {}) if isinstance(parsed.get("hook_variants"), dict) else {}
    raw_blueprints = parsed.get("blueprints", {}) if isinstance(parsed.get("blueprints"), dict) else {}

    for target in selected_targets:
        plat = target["platform"]
        hooks = raw_hooks.get(plat)
        if not isinstance(hooks, list) or len(hooks) < 2:
            hooks = [
                f"Why most teams miss the real bottleneck in {raw_seed[:60]}",
                f"The data-backed shift happening right now in {raw_seed[:60]}",
            ]
        hook_variants[plat] = [str(h) for h in hooks[:2]]
        blueprints[plat] = str(
            raw_blueprints.get(plat)
            or f"Hook -> Evidence ({len(evidence_ledger)} verified claims) -> Actionable takeaway -> CTA"
        )

    angle = SelectedAngle(
        thesis=str(parsed.get("thesis") or raw_seed),
        angle_type=str(parsed.get("angle_type") or ("contrarian" if dedup.is_duplicate else "analytical")),
        pivoted=dedup.is_duplicate,
        pivot_reason=(
            f"Cosine similarity {dedup.max_similarity:.2f} > 0.82 over 60d window"
            if dedup.is_duplicate
            else None
        ),
        max_similarity_60d=dedup.max_similarity,
        hook_variants=hook_variants,
        blueprints=blueprints,
    )

    return {
        "selected_targets": selected_targets,
        "selected_angle": angle.model_dump(),
        "usd_spent": providers.finops.campaign_usd_spent,
    }
