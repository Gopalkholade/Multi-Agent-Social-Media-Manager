"""ARQ async worker tasks: campaign orchestration, idempotent publish, and analytics sync."""
from __future__ import annotations

import logging
import statistics
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from arq import create_pool, cron
from arq.connections import RedisSettings
from langgraph.types import Command
from sqlalchemy import select

from src.agents.graph import build_campaign_graph
from src.agents.state import CampaignState
from src.core.config import WorkspaceMode, get_settings
from src.core.security import decrypt_secret, normalize_local_redis_url
from src.db.models import Campaign, CommentReply, PublishedPost, Tenant, TenantOAuthToken
from src.db.session import get_session_factory
from src.providers.llm_provider import deterministic_hash_embedding
from src.providers.registry import ProviderBundle, ProviderRegistry
from src.publishers.base import (
    BasePublisher,
    claim_idempotency_slot,
    release_idempotency_slot,
    sanitize_campaign_media_assets,
    update_published_external_id,
)
from src.publishers.facebook import FacebookPublisher
from src.publishers.linkedin import LinkedInPublisher
from src.publishers.links import build_comment_url, build_post_url
from src.publishers.x_twitter import XTwitterPublisher
from src.workers.cron import check_expiring_tokens, check_monthly_budget_reset
from src.workers.queue import enqueue_arq_job, enqueue_arq_jobs

logger = logging.getLogger(__name__)

PUBLISHERS: dict[str, BasePublisher] = {
    "facebook": FacebookPublisher(),
    "linkedin": LinkedInPublisher(),
    "x": XTwitterPublisher(),
}


def summarize_failure_reason(
    gate_reports: dict[str, Any] | None,
    error_text: str | None = None,
) -> str | None:
    """Build a concise human-readable failure reason from gate reports and/or error text."""
    reports = gate_reports or {}
    parts: list[str] = []

    preflight = reports.get("preflight")
    if isinstance(preflight, dict) and preflight.get("passed") is False:
        missing = preflight.get("missing_oauth_platforms") or []
        if missing:
            parts.append(
                f"Preflight failed: missing active OAuth token(s) for {', '.join(missing)}"
            )
        else:
            parts.append("Preflight check failed")

    publish = reports.get("publish")
    if isinstance(publish, dict) and publish.get("passed") is False:
        errors = publish.get("errors") or []
        if errors:
            parts.append("Publish failed: " + "; ".join(str(e) for e in errors))
        else:
            parts.append("Publishing failed")

    for gate_name in ("audit", "legal", "penalizer", "moderator"):
        gate = reports.get(gate_name)
        if isinstance(gate, dict) and gate.get("passed") is False:
            score = gate.get("score")
            feedback = gate.get("feedback")
            label = f"{gate_name.upper()}" + (f" ({score}/10)" if score is not None else "")
            parts.append(f"{label}: {feedback}" if feedback else f"{label} check failed")

    if error_text and error_text not in parts:
        cleaned = str(error_text).strip()
        if cleaned and not any(cleaned in p for p in parts):
            parts.append(cleaned)

    return " | ".join(parts) if parts else None


def _resolve_tenant_providers(tenant: Tenant, campaign: Campaign) -> ProviderBundle:
    return ProviderRegistry.resolve(
        service_tier=tenant.service_tier,
        tier_config=tenant.tier_config,
        encrypted_byok_keys=tenant.encrypted_byok_keys,
        monthly_budget_usd=float(tenant.monthly_budget_usd),
        current_month_spend_usd=float(tenant.current_month_spend_usd),
        quality_boost=campaign.quality_boost,
    )


@asynccontextmanager
async def _open_campaign_graph(providers: Any, session: Any) -> AsyncIterator[Any]:
    """Yield a compiled graph while keeping the Postgres checkpointer open for its full run."""
    settings = get_settings()
    if not settings.langgraph_pg_uri:
        yield build_campaign_graph(providers, session)
        return

    saver_cm = None
    checkpointer = None
    try:
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        saver_cm = AsyncPostgresSaver.from_conn_string(settings.langgraph_pg_uri)
        checkpointer = await saver_cm.__aenter__()
        await checkpointer.setup()
    except Exception as exc:
        if saver_cm is not None and checkpointer is not None:
            await saver_cm.__aexit__(type(exc), exc, exc.__traceback__)
        logger.debug("Falling back to MemorySaver checkpointer: %s", exc)
        yield build_campaign_graph(providers, session)
        return

    try:
        yield build_campaign_graph(providers, session, checkpointer=checkpointer)
    finally:
        await saver_cm.__aexit__(None, None, None)


def _interrupt_payload(result: Any) -> Any | None:
    """Return the interrupt payload when a graph run paused for human input.

    LangGraph's ``ainvoke`` returns ``{"__interrupt__": (Interrupt(...),)}`` when a node
    calls ``interrupt(...)``; a completed run returns the state dict instead.
    """
    if isinstance(result, dict) and "__interrupt__" in result:
        interrupts = result["__interrupt__"]
        if interrupts:
            first = interrupts[0]
            return getattr(first, "value", first)
    interrupts = getattr(result, "interrupts", None)
    if interrupts:
        first = interrupts[0]
        return getattr(first, "value", first)
    return None


def _graph_values(result: Any, fallback: dict[str, Any]) -> dict[str, Any]:
    values = getattr(result, "value", None)
    if values is None and isinstance(result, dict) and "__interrupt__" not in result:
        values = result
    if values is None:
        values = fallback
    return dict(values)


def compute_engagement_rate(metrics: dict[str, Any]) -> float:
    """Compute engagement rate = (reactions + comments + shares) / max(impressions, 1)."""
    impressions = max(int(metrics.get("impressions", 0)), 1)
    interactions = (
        int(metrics.get("reactions", 0))
        + int(metrics.get("comments", 0))
        + int(metrics.get("shares", 0))
    )
    return interactions / impressions


async def execute_campaign_for_session(
    session: Any,
    campaign: Campaign,
    tenant: Tenant,
) -> Campaign:
    """Run the 7-agent LangGraph DAG, persist state, and dispatch HITL or auto-publish."""
    tokens_result = await session.execute(
        select(TenantOAuthToken).where(
            TenantOAuthToken.tenant_id == tenant.tenant_id,
            TenantOAuthToken.status.in_(["ACTIVE", "EXPIRING_SOON"]),
        )
    )
    available_platforms = sorted({tok.platform for tok in tokens_result.scalars().all()})
    selected_targets = list(campaign.selected_targets or [])

    # Pre-flight OAuth check in AUTO_PILOT so we don't burn LLM budget on unconnected platforms.
    if (
        tenant.workspace_mode == WorkspaceMode.AUTO_PILOT.value
        and selected_targets
    ):
        missing_platforms = sorted(
            {t["platform"] for t in selected_targets if t.get("platform") not in available_platforms}
        )
        if missing_platforms:
            reports = dict(campaign.gate_reports or {})
            reports["preflight"] = {
                "passed": False,
                "missing_oauth_platforms": missing_platforms,
            }
            campaign.gate_reports = reports
            campaign.status = "FAILED"
            campaign.failure_reason = summarize_failure_reason(reports)
            await session.commit()
            await session.refresh(campaign)
            return campaign

    try:
        providers = _resolve_tenant_providers(tenant, campaign)

        initial_state: CampaignState = {
            "tenant_id": str(tenant.tenant_id),
            "campaign_id": str(campaign.campaign_id),
            "raw_seed": campaign.raw_seed,
            "quality_boost": campaign.quality_boost,
            "workspace_mode": tenant.workspace_mode,
            "domain_profile": tenant.domain_profile,
            "style_dna": tenant.style_dna,
            "compliance_profile": tenant.compliance_profile,
            "selected_targets": selected_targets,
            "attached_artifact_ids": list(campaign.attached_artifact_ids or []),
            "available_platforms": available_platforms,
            "evidence_ledger": list(campaign.evidence_ledger or []),
            "drafts": dict(campaign.drafts or {}),
            "gate_reports": dict(campaign.gate_reports or {}),
            "retry_count": campaign.retry_count,
            "usd_spent": float(campaign.usd_spent),
            "billing_source": providers.finops.billing_source.value,
            "status": campaign.status,
            "hitl_approved": None,
        }

        config = {"configurable": {"thread_id": str(campaign.campaign_id)}}
        async with _open_campaign_graph(providers, session) as graph:
            result = await graph.ainvoke(initial_state, config=config)
            if _interrupt_payload(result) is not None:
                snapshot = await graph.aget_state(config)
                result_state = dict(snapshot.values or initial_state)
                result_state["status"] = "AWAITING_HITL"
            else:
                result_state = _graph_values(result, initial_state)
    except Exception as exc:
        logger.exception("Campaign %s execution failed", campaign.campaign_id)
        campaign.status = "FAILED"
        campaign.failure_reason = f"Execution error: {exc}"
        await session.commit()
        await session.refresh(campaign)
        raise

    campaign.selected_targets = result_state.get("selected_targets", [])
    campaign.evidence_ledger = result_state.get("evidence_ledger", [])
    campaign.selected_angle = result_state.get("selected_angle")
    campaign.drafts = result_state.get("drafts", {})
    campaign.gate_reports = result_state.get("gate_reports", {})
    campaign.retry_count = int(result_state.get("retry_count", 0))
    campaign.usd_spent = Decimal(str(round(providers.finops.campaign_usd_spent, 4)))
    campaign.billing_source = providers.finops.billing_source.value
    campaign.status = str(result_state.get("status", "AWAITING_HITL"))
    if campaign.status == "FAILED":
        campaign.failure_reason = (
            summarize_failure_reason(campaign.gate_reports, result_state.get("error"))
            or "Campaign failed during generation or verification."
        )
    else:
        campaign.failure_reason = None

    if providers.finops.billing_source.value == "PLATFORM":
        tenant.current_month_spend_usd = (
            Decimal(str(tenant.current_month_spend_usd)) + campaign.usd_spent
        )

    await session.commit()
    await session.refresh(campaign)

    if campaign.status == "AWAITING_HITL" and tenant.telegram_chat_id:
        from src.api.telegram_bot import send_hitl_preview

        try:
            await send_hitl_preview(tenant.telegram_chat_id, campaign)
        except Exception:
            pass

    if campaign.status == "APPROVED" and tenant.workspace_mode == WorkspaceMode.AUTO_PILOT.value:
        await publish_campaign_for_session(session, campaign, tenant)
        await session.refresh(campaign)

    return campaign


async def run_campaign_task(ctx: dict[str, Any], campaign_id_str: str) -> dict[str, Any]:
    """ARQ task executing the 7-agent LangGraph DAG for a campaign."""
    campaign_id = UUID(campaign_id_str)
    factory = get_session_factory()

    async with factory() as session:
        campaign = await session.get(Campaign, campaign_id)
        if campaign is None:
            return {"error": f"Campaign {campaign_id} not found"}
        tenant = await session.get(Tenant, campaign.tenant_id)
        if tenant is None:
            return {"error": f"Tenant {campaign.tenant_id} not found"}

        await execute_campaign_for_session(session, campaign, tenant)
        return {"campaign_id": str(campaign.campaign_id), "status": campaign.status}


async def resume_campaign_for_session(
    session: Any,
    campaign: Campaign,
    tenant: Tenant,
    decision: str,
) -> Campaign:
    """Resume a campaign paused on the HITL interrupt with the human decision."""
    providers = _resolve_tenant_providers(tenant, campaign)
    config = {"configurable": {"thread_id": str(campaign.campaign_id)}}
    async with _open_campaign_graph(providers, session) as graph:
        snapshot = await graph.aget_state(config)
        if not snapshot.interrupts:
            # No paused checkpoint in this process (e.g. in-memory saver or cross-process
            # approval): still run publishing when the human approved.
            if decision == "approve" and campaign.status == "APPROVED":
                await publish_campaign_for_session(session, campaign, tenant)
                await session.refresh(campaign)
            return campaign
        result = await graph.ainvoke(Command(resume=decision), config=config)
    result_state = _graph_values(result, dict(campaign.gate_reports or {}))
    campaign.drafts = result_state.get("drafts", campaign.drafts)
    campaign.gate_reports = result_state.get("gate_reports", campaign.gate_reports)
    campaign.usd_spent = Decimal(str(round(providers.finops.campaign_usd_spent, 4)))
    campaign.status = str(result_state.get("status", campaign.status))
    if decision == "reject" or campaign.status == "FAILED":
        campaign.failure_reason = (
            summarize_failure_reason(campaign.gate_reports, result_state.get("error"))
            or "Rejected by human reviewer (HITL)."
        )
    else:
        campaign.failure_reason = None
    await session.commit()
    await session.refresh(campaign)

    if campaign.status == "APPROVED":
        await publish_campaign_for_session(session, campaign, tenant)
        await session.refresh(campaign)
    return campaign


async def resume_campaign_task(
    ctx: dict[str, Any],
    campaign_id_str: str,
    decision: str = "approve",
) -> dict[str, Any]:
    """ARQ task resuming a HITL-paused campaign after approve/reject."""
    campaign_id = UUID(campaign_id_str)
    factory = get_session_factory()
    async with factory() as session:
        campaign = await session.get(Campaign, campaign_id)
        if campaign is None:
            return {"error": f"Campaign {campaign_id} not found"}
        tenant = await session.get(Tenant, campaign.tenant_id)
        if tenant is None:
            return {"error": f"Tenant {campaign.tenant_id} not found"}
        await resume_campaign_for_session(session, campaign, tenant, decision)
        return {"campaign_id": str(campaign.campaign_id), "status": campaign.status}


async def publish_campaign_for_session(
    session: Any,
    campaign: Campaign,
    tenant: Tenant,
    draft_keys_filter: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Idempotently publish approved drafts (with optional staggered cross-platform delay)."""
    providers = _resolve_tenant_providers(tenant, campaign)
    dry_run = tenant.workspace_mode == WorkspaceMode.DRY_RUN.value
    results: list[dict[str, Any]] = []
    publish_errors: list[str] = []
    failed = False

    tokens_result = await session.execute(
        select(TenantOAuthToken).where(
            TenantOAuthToken.tenant_id == tenant.tenant_id,
            TenantOAuthToken.status.in_(["ACTIVE", "EXPIRING_SOON"]),
        )
    )
    tokens_by_platform = {tok.platform: tok for tok in tokens_result.scalars().all()}

    drafts_dict = dict(campaign.drafts or {})
    all_keys = list(drafts_dict.keys())
    stagger_minutes = int(
        (campaign.gate_reports or {}).get("stagger_minutes")
        or (tenant.domain_profile or {}).get("platform_rules", {}).get("stagger_minutes", 0)
        or 0
    )

    deferred_keys: list[tuple[int, str]] = []
    if draft_keys_filter is None and stagger_minutes > 0 and len(all_keys) > 1 and not dry_run:
        target_keys = [all_keys[0]]
        deferred_keys = [(idx, k) for idx, k in enumerate(all_keys[1:], start=1)]
    elif draft_keys_filter is not None:
        target_keys = [k for k in all_keys if k in draft_keys_filter]
    else:
        target_keys = all_keys

    for draft_key in target_keys:
        draft = drafts_dict[draft_key]
        platform = draft.get("platform", "")
        format_type = draft.get("format_type", "post")
        publisher = PUBLISHERS.get(platform)
        if publisher is None:
            results.append(
                {"platform": platform, "draft_key": draft_key, "error": "no_publisher"}
            )
            publish_errors.append(f"{platform} ({format_type}): unsupported platform publisher")
            failed = True
            continue

        tok = tokens_by_platform.get(platform)
        if not dry_run and tok is None:
            results.append(
                {
                    "platform": platform,
                    "draft_key": draft_key,
                    "error": "missing_oauth_token",
                }
            )
            publish_errors.append(
                f"{platform} ({format_type}): missing active OAuth token — connect {platform} in Channels & Keys"
            )
            failed = True
            continue

        body_copy = draft.get("body_copy", "")
        try:
            content_embedding = await providers.llm.embed(body_copy)
        except Exception:
            content_embedding = deterministic_hash_embedding(body_copy)

        idempotency_key, claimed_post_id = await claim_idempotency_slot(
            session,
            tenant_id=tenant.tenant_id,
            campaign_id=campaign.campaign_id,
            platform=platform,
            format_type=format_type,
            published_copy=body_copy,
            content_embedding=content_embedding,
        )
        if claimed_post_id is None:
            results.append({"platform": platform, "skipped_duplicate": True})
            continue

        access_token = decrypt_secret(tok.encrypted_access_token) if tok else ""
        account_id = tok.platform_account_id if tok else "dry_run_account"

        safe_media = sanitize_campaign_media_assets(
            draft.get("media_assets"),
            campaign.campaign_id,
            get_settings().local_assets_dir,
        )
        publish_draft = {**draft, "media_assets": safe_media}
        if platform == "facebook" and format_type == "reel":
            publish_draft["wait_for_ready"] = False
        try:
            pub_res = await publisher.publish(
                account_id=account_id,
                access_token=access_token,
                draft=publish_draft,
                idempotency_key=idempotency_key,
                dry_run=dry_run,
            )
        except Exception as exc:  # publisher network/API failure must not lose the batch
            await release_idempotency_slot(session, claimed_post_id)
            results.append(
                {
                    "platform": platform,
                    "draft_key": draft_key,
                    "post_id": str(claimed_post_id),
                    "error": f"publish_failed: {exc}",
                }
            )
            publish_errors.append(f"{platform} ({format_type}): {exc}")
            failed = True
            continue

        if not dry_run and not pub_res.external_post_id:
            await release_idempotency_slot(session, claimed_post_id)
            results.append(
                {
                    "platform": platform,
                    "draft_key": draft_key,
                    "post_id": str(claimed_post_id),
                    "error": "no_external_post_id",
                }
            )
            publish_errors.append(
                f"{platform} ({format_type}): platform did not return an external post ID"
            )
            failed = True
            continue

        if pub_res.external_post_id:
            await update_published_external_id(session, claimed_post_id, pub_res.external_post_id)

        if (
            not dry_run
            and pub_res.external_post_id
            and (pub_res.raw_response or {}).get("processing_pending")
        ):
            await enqueue_arq_job(
                "poll_fb_reel_status",
                str(tenant.tenant_id),
                pub_res.external_post_id,
                draft.get("first_comment"),
                0,
                _defer_by=timedelta(seconds=15),
                pool_factory=create_pool,
            )

        results.append(
            {
                "platform": platform,
                "draft_key": draft_key,
                "post_id": str(claimed_post_id),
                "external_post_id": pub_res.external_post_id,
                "dry_run": pub_res.dry_run,
            }
        )

    reports = dict(campaign.gate_reports or {})
    reports["publish"] = {
        "passed": not failed,
        "dry_run": dry_run,
        "errors": publish_errors,
        "results": results,
    }
    campaign.gate_reports = reports

    if dry_run:
        campaign.status = "APPROVED"
        campaign.failure_reason = None
    elif failed:
        campaign.status = "FAILED"
        campaign.failure_reason = (
            "Publish failed: " + "; ".join(publish_errors)
            if publish_errors
            else "Publishing failed."
        )
    elif deferred_keys:
        await enqueue_arq_jobs(
            [
                (
                    "publish_campaign_draft_task",
                    (str(campaign.campaign_id), d_key),
                    timedelta(minutes=offset_idx * stagger_minutes),
                )
                for offset_idx, d_key in deferred_keys
            ],
            pool_factory=create_pool,
        )
        campaign.status = "PUBLISHED"
        campaign.failure_reason = None
    else:
        campaign.status = "PUBLISHED"
        campaign.failure_reason = None
    await session.commit()
    return results


async def publish_campaign_draft_task(
    ctx: dict[str, Any], campaign_id_str: str, draft_key: str
) -> dict[str, Any]:
    """ARQ deferred task publishing a single staggered cross-platform draft."""
    factory = get_session_factory()
    async with factory() as session:
        campaign = await session.get(Campaign, UUID(campaign_id_str))
        if campaign is None:
            return {"error": "Campaign not found"}
        tenant = await session.get(Tenant, campaign.tenant_id)
        if tenant is None:
            return {"error": "Tenant not found"}
        results = await publish_campaign_for_session(
            session, campaign, tenant, draft_keys_filter={draft_key}
        )
        return {"campaign_id": campaign_id_str, "draft_key": draft_key, "published": results}


async def publish_campaign_task(ctx: dict[str, Any], campaign_id_str: str) -> dict[str, Any]:
    factory = get_session_factory()
    async with factory() as session:
        campaign = await session.get(Campaign, UUID(campaign_id_str))
        if campaign is None:
            return {"error": "Campaign not found"}
        tenant = await session.get(Tenant, campaign.tenant_id)
        if tenant is None:
            return {"error": "Tenant not found"}
        results = await publish_campaign_for_session(session, campaign, tenant)
        return {"campaign_id": campaign_id_str, "published": results}


async def evaluate_outlier_winner(
    session: Any,
    post: PublishedPost,
    metrics: dict[str, Any],
    window: str = "24h",
) -> bool:
    """Update metrics_24h/72h and set is_outlier_winner=True if rate > 1.5 * tenant_30d_median."""
    settings = get_settings()
    rate = compute_engagement_rate(metrics)
    payload = {**metrics, "engagement_rate": round(rate, 6)}
    if window == "72h":
        post.metrics_72h = payload
    else:
        post.metrics_24h = payload

    cutoff = datetime.now(UTC) - timedelta(days=30)
    recent_posts = (
        await session.execute(
            select(PublishedPost).where(
                PublishedPost.tenant_id == post.tenant_id,
                PublishedPost.published_at >= cutoff,
                PublishedPost.post_id != post.post_id,
            )
        )
    ).scalars().all()

    rates = []
    for p in recent_posts:
        m = p.metrics_72h or p.metrics_24h
        if m:
            rates.append(compute_engagement_rate(m))

    median_rate = statistics.median(rates) if rates else 0.0
    is_winner = bool(rates and rate > settings.outlier_winner_multiplier * median_rate)
    if is_winner:
        post.is_outlier_winner = True

    await session.commit()
    return is_winner


async def analytics_sync_task(
    ctx: dict[str, Any],
    post_id_str: str | None = None,
    window: str = "24h",
) -> dict[str, Any]:
    """Sync +24h / +72h engagement metrics across platforms and detect outlier winners."""
    factory = get_session_factory()
    updated = 0
    winners = 0
    touched_tenant_ids: set[UUID] = set()

    async with factory() as session:
        stmt = select(PublishedPost).where(PublishedPost.external_post_id.is_not(None))
        if post_id_str:
            stmt = stmt.where(PublishedPost.post_id == UUID(post_id_str))
        else:
            now = datetime.now(UTC)
            if window == "72h":
                stmt = stmt.where(
                    PublishedPost.metrics_72h.is_(None),
                    PublishedPost.published_at <= now - timedelta(hours=72),
                )
            else:
                stmt = stmt.where(
                    PublishedPost.metrics_24h.is_(None),
                    PublishedPost.published_at <= now - timedelta(hours=24),
                )
        posts = list((await session.execute(stmt)).scalars().all())

        for post in posts:
            publisher = PUBLISHERS.get(post.platform)
            if publisher is None or not post.external_post_id:
                continue
            tok = await session.scalar(
                select(TenantOAuthToken).where(
                    TenantOAuthToken.tenant_id == post.tenant_id,
                    TenantOAuthToken.platform == post.platform,
                )
            )
            if not tok:
                continue
            try:
                metrics = await publisher.fetch_post_metrics(
                    post.external_post_id, decrypt_secret(tok.encrypted_access_token)
                )
                if metrics and await evaluate_outlier_winner(session, post, metrics, window=window):
                    winners += 1
                if metrics is not None:
                    updated += 1
                    touched_tenant_ids.add(post.tenant_id)
            except Exception:
                continue

        if touched_tenant_ids:
            from src.agents.strategy_evaluator import evaluate_and_adjust_strategy

            for tid in touched_tenant_ids:
                t_obj = await session.get(Tenant, tid)
                if t_obj is not None:
                    await evaluate_and_adjust_strategy(session, t_obj, persist=True)

    return {"updated": updated, "outlier_winners": winners, "strategies_adjusted": len(touched_tenant_ids)}


async def check_analytics_sync(ctx: dict[str, Any]) -> dict[str, Any]:
    """Cron heartbeat that runs the +24h/+72h analytics sync for both windows."""
    results: dict[str, Any] = {}
    for window in ("24h", "72h"):
        results[window] = await analytics_sync_task(ctx, window=window)
    return results


async def check_scheduled_campaigns(ctx: dict[str, Any]) -> dict[str, Any]:
    """Cron heartbeat that enqueues campaigns whose scheduled_at is due."""
    factory = get_session_factory()
    now = datetime.now(UTC)
    enqueued = 0
    async with factory() as session:
        rows = (
            await session.execute(
                select(Campaign).where(
                    Campaign.scheduled_at.is_not(None),
                    Campaign.scheduled_at <= now,
                    Campaign.status == "SCHEDULED",
                )
            )
        ).scalars().all()
        for campaign in rows:
            campaign.status = "RUNNING"
            await session.commit()
            if await enqueue_arq_job(
                "run_campaign_task", str(campaign.campaign_id), pool_factory=create_pool
            ):
                enqueued += 1
    return {"enqueued": enqueued}


async def poll_fb_reel_status(
    ctx: dict[str, Any],
    tenant_id_str: str,
    video_id: str,
    first_comment: str | None = None,
    attempt: int = 0,
) -> dict[str, Any]:
    """ARQ background task polling Facebook Reel transcoding status until ready."""
    tenant_id = UUID(tenant_id_str)
    factory = get_session_factory()
    async with factory() as session:
        tok = await session.scalar(
            select(TenantOAuthToken).where(
                TenantOAuthToken.tenant_id == tenant_id,
                TenantOAuthToken.platform == "facebook",
                TenantOAuthToken.status.in_(["ACTIVE", "EXPIRING_SOON"]),
            )
        )
        if not tok:
            return {"video_id": video_id, "error": "missing_oauth_token"}

        fb = PUBLISHERS["facebook"]
        if not isinstance(fb, FacebookPublisher):
            return {"video_id": video_id, "error": "no_facebook_publisher"}

        ready, comment_id = await fb.check_reel_ready_and_comment(
            video_id=video_id,
            access_token=decrypt_secret(tok.encrypted_access_token),
            first_comment=first_comment,
        )
        if ready:
            return {"video_id": video_id, "ready": True, "first_comment_id": comment_id}

        if attempt < 10:
            await enqueue_arq_job(
                "poll_fb_reel_status",
                tenant_id_str,
                video_id,
                first_comment,
                attempt + 1,
                _defer_by=timedelta(seconds=15),
                pool_factory=create_pool,
            )
        return {"video_id": video_id, "ready": False, "attempt": attempt}


async def early_velocity_check_task(ctx: dict[str, Any] | None = None) -> dict[str, int]:
    """Monitor 30m-150m old posts for early momentum and send Telegram alerts with direct comment links."""
    from src.api.telegram_bot import send_early_velocity_alert

    factory = get_session_factory()
    now = datetime.now(UTC)
    checked = 0
    alerted = 0

    async with factory() as session:
        rows = (
            await session.execute(
                select(PublishedPost).where(
                    PublishedPost.external_post_id.is_not(None),
                    PublishedPost.published_at >= now - timedelta(minutes=150),
                    PublishedPost.published_at <= now - timedelta(minutes=30),
                )
            )
        ).scalars().all()

        for post in rows:
            existing_m = dict(post.metrics_24h or {})
            if existing_m.get("velocity_alerted"):
                continue
            publisher = PUBLISHERS.get(post.platform)
            if publisher is None or not post.external_post_id:
                continue
            tok = await session.scalar(
                select(TenantOAuthToken).where(
                    TenantOAuthToken.tenant_id == post.tenant_id,
                    TenantOAuthToken.platform == post.platform,
                )
            )
            tenant = await session.get(Tenant, post.tenant_id)
            if not tok or not tenant or not tenant.telegram_chat_id:
                continue
            try:
                metrics = await publisher.fetch_post_metrics(
                    post.external_post_id, decrypt_secret(tok.encrypted_access_token)
                )
            except Exception:
                continue
            checked += 1
            if not metrics:
                continue

            reactions = int(metrics.get("reactions", 0) or 0)
            comments = int(metrics.get("comments", 0) or 0)
            shares = int(metrics.get("shares", 0) or 0)
            has_momentum = comments >= 1 or reactions >= 5 or shares >= 1
            if not has_momentum:
                continue

            queued_comments = (
                await session.execute(
                    select(CommentReply)
                    .where(
                        CommentReply.tenant_id == post.tenant_id,
                        CommentReply.platform == post.platform,
                        CommentReply.status == "QUEUED",
                    )
                    .order_by(CommentReply.created_at.desc())
                    .limit(3)
                )
            ).scalars().all()
            comment_links = [
                {
                    "text": c.comment_text[:60],
                    "url": build_comment_url(post.platform, c.comment_id, post.external_post_id),
                }
                for c in queued_comments
            ]
            post_url = build_post_url(post.platform, post.external_post_id)
            sent = await send_early_velocity_alert(
                tenant.telegram_chat_id,
                platform=post.platform,
                post_url=post_url,
                metrics=metrics,
                comment_links=comment_links,
            )
            if sent:
                existing_m.update(metrics)
                existing_m["velocity_alerted"] = True
                post.metrics_24h = existing_m
                await session.commit()
                alerted += 1

    return {"checked": checked, "velocity_alerts_sent": alerted}


async def check_trending_topics(ctx: dict[str, Any] | None = None) -> dict[str, int]:
    """Daily cron scanning RSS/HN/Web trends and pushing 1-tap Telegram campaign proposals."""
    from src.agents.trend_watcher import scan_trends_for_tenant
    from src.api.telegram_bot import send_trend_suggestions_alert

    factory = get_session_factory()
    tenants_scanned = 0
    suggestions_total = 0

    async with factory() as session:
        tenants = (await session.execute(select(Tenant))).scalars().all()
        for tenant in tenants:
            try:
                providers = ProviderRegistry.resolve(
                    service_tier=tenant.service_tier,
                    tier_config=tenant.tier_config,
                    encrypted_byok_keys=tenant.encrypted_byok_keys,
                    monthly_budget_usd=float(tenant.monthly_budget_usd),
                    current_month_spend_usd=float(tenant.current_month_spend_usd),
                )
                suggestions = await scan_trends_for_tenant(session, tenant, providers, max_suggestions=3)
                tenants_scanned += 1
                suggestions_total += len(suggestions)
                if suggestions and tenant.telegram_chat_id:
                    await send_trend_suggestions_alert(
                        tenant.telegram_chat_id, tenant.tenant_id, suggestions
                    )
            except Exception:
                continue

    return {"tenants_scanned": tenants_scanned, "suggestions": suggestions_total}


class WorkerSettings:
    functions = [
        run_campaign_task,
        publish_campaign_task,
        publish_campaign_draft_task,
        analytics_sync_task,
        early_velocity_check_task,
        resume_campaign_task,
        poll_fb_reel_status,
    ]
    cron_jobs = [
        check_expiring_tokens,
        check_monthly_budget_reset,
        cron(check_analytics_sync, minute=0),
        cron(early_velocity_check_task, minute=15),
        cron(check_scheduled_campaigns, second=0),
        cron(check_trending_topics, hour=7, minute=30),
    ]
    redis_settings = RedisSettings.from_dsn(normalize_local_redis_url(get_settings().redis_url))
