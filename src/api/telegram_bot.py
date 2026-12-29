"""Telegram HITL preview & 1-tap approval bot via aiogram."""
from __future__ import annotations

import asyncio
import logging
from uuid import UUID

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select

from src.core.config import get_settings
from src.core.security import decrypt_secret
from src.db.models import Campaign, CommentReply, Tenant, TenantOAuthToken
from src.db.session import get_session_factory
from src.workers.queue import enqueue_arq_job
from src.workers.tasks import PUBLISHERS, resume_campaign_for_session

logger = logging.getLogger(__name__)
telegram_router = Router()


def build_hitl_keyboard(campaign_id: UUID | str) -> InlineKeyboardMarkup:
    cid = str(campaign_id)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Approve & Publish", callback_data=f"hitl:approve:{cid}"),
                InlineKeyboardButton(text="Reject", callback_data=f"hitl:reject:{cid}"),
            ]
        ]
    )


def format_hitl_preview(campaign: Campaign) -> str:
    lines = [
        f"Campaign: {campaign.campaign_id}",
        f"Seed: {campaign.raw_seed[:120]}",
        f"Spend: ${float(campaign.usd_spent):.4f}",
        "",
    ]
    for key, draft in (campaign.drafts or {}).items():
        body = str(draft.get("body_copy", ""))[:1000]
        lines.append(f"[{key}]\n{body}\n")
    return "\n".join(lines)[:3800]


def format_hitl_confirmation(campaign: Campaign, action: str) -> str:
    """Build a human-readable confirmation message after HITL approve or reject."""
    if action == "reject":
        return (
            f"Campaign rejected.\n"
            f"Campaign ID: {campaign.campaign_id}\n"
            f"Status: {campaign.status}"
        )
    if campaign.status == "PUBLISHED":
        return (
            f"Campaign approved & published!\n"
            f"Campaign ID: {campaign.campaign_id}\n"
            f"Status: {campaign.status}"
        )
    if campaign.status == "APPROVED":
        return (
            f"Campaign approved (DRY_RUN simulation).\n"
            f"Campaign ID: {campaign.campaign_id}\n"
            f"Status: {campaign.status}"
        )
    return (
        f"Campaign approved, but publishing failed (check OAuth tokens / logs).\n"
        f"Campaign ID: {campaign.campaign_id}\n"
        f"Status: {campaign.status}"
    )


async def _send_telegram_message(
    chat_id: str,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    settings = get_settings()
    if not settings.telegram_bot_token or not chat_id:
        return False
    bot = Bot(token=settings.telegram_bot_token)
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=reply_markup,
        )
        return True
    finally:
        await bot.session.close()


async def send_hitl_confirmation(chat_id: str, campaign: Campaign, action: str) -> bool:
    return await _send_telegram_message(chat_id, format_hitl_confirmation(campaign, action))


async def send_token_expiry_alert(
    chat_id: str,
    platform: str,
    account_id: str,
    expires_at: str,
) -> bool:
    text = (
        f"OAuth token expiring within 48h.\n"
        f"Platform: {platform}\n"
        f"Account: {account_id}\n"
        f"Expires at: {expires_at}\n"
        f"Please reconnect via POST /tenants/{{tenant_id}}/oauth."
    )
    return await _send_telegram_message(chat_id, text)


async def send_hitl_preview(chat_id: str, campaign: Campaign) -> bool:
    return await _send_telegram_message(
        chat_id,
        format_hitl_preview(campaign),
        reply_markup=build_hitl_keyboard(campaign.campaign_id),
    )


async def send_early_velocity_alert(
    chat_id: str,
    *,
    platform: str,
    post_url: str | None,
    metrics: dict[str, int],
    comment_links: list[dict[str, str | None]] | None = None,
) -> bool:
    """Alert tenant when a recent post gets early traction, including direct links to reply on the go."""
    lines = [
        f"Early Velocity Alert ({platform.upper()})!",
        f"Impressions: {metrics.get('impressions', 0)} | Reactions: {metrics.get('reactions', 0)} | "
        f"Comments: {metrics.get('comments', 0)} | Shares: {metrics.get('shares', 0)}",
        "Early replies strongly amplify distribution:",
    ]
    buttons: list[list[InlineKeyboardButton]] = []
    if post_url:
        buttons.append([InlineKeyboardButton(text=f"Open {platform.upper()} Post & Reply", url=post_url)])
    for idx, c in enumerate(comment_links or [], start=1):
        lines.append(f"{idx}. \"{c.get('text', '')}\"")
        if c.get("url"):
            buttons.append(
                [InlineKeyboardButton(text=f"Reply to Comment #{idx}", url=str(c["url"]))]
            )
    markup = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
    return await _send_telegram_message(chat_id, "\n".join(lines)[:3800], reply_markup=markup)


async def send_comment_reply_alert(
    chat_id: str,
    reply: CommentReply,
    comment_url: str | None,
) -> bool:
    """Notify user of a queued comment with BOTH a direct native link button and 1-tap AI send."""
    lines = [
        f"New {reply.platform.upper()} Question Comment:",
        f"\"{reply.comment_text[:300]}\"",
        "",
        f"Suggested Reply: {reply.suggested_reply or '(none)'}",
    ]
    buttons: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="Send AI Reply Now", callback_data=f"reply_approve:{reply.reply_id}")]
    ]
    if comment_url:
        buttons.append([InlineKeyboardButton(text=f"Open Comment on {reply.platform.upper()}", url=comment_url)])
    return await _send_telegram_message(
        chat_id,
        "\n".join(lines)[:3800],
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


async def send_trend_suggestions_alert(
    chat_id: str,
    tenant_id: UUID,
    suggestions: list[dict[str, str]],
) -> bool:
    """Send proactive daily trend picks with 1-tap Draft buttons."""
    lines = ["Proactive Trend Opportunities (Non-Duplicate 60d):"]
    buttons: list[list[InlineKeyboardButton]] = []
    for idx, s in enumerate(suggestions[:3]):
        lines.append(f"{idx + 1}. {s.get('title', '')}\n   {s.get('url', '')}")
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"Draft #{idx + 1}: {s.get('title', '')[:28]}",
                    callback_data=f"trend_draft:{tenant_id}:{idx}",
                )
            ]
        )
    return await _send_telegram_message(
        chat_id,
        "\n".join(lines)[:3800],
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None,
    )


@telegram_router.message(CommandStart())
async def handle_start(message: Message) -> None:
    """Reply with the user's chat_id and user_id for tenant onboarding."""
    uid = message.from_user.id if message.from_user else message.chat.id
    await message.answer(
        f"Connected! Your Telegram chat_id is:\n<code>{message.chat.id}</code>\n"
        f"Your user_id is: <code>{uid}</code>",
        parse_mode="HTML",
    )


def _is_authorized_telegram_actor(callback: CallbackQuery, tenant: Tenant) -> bool:
    chat_id = str(callback.message.chat.id) if callback.message else None
    if not tenant.telegram_chat_id or chat_id != str(tenant.telegram_chat_id):
        return False
    allowed = {str(uid).strip() for uid in (tenant.telegram_allowed_user_ids or []) if str(uid).strip()}
    user_id = str(callback.from_user.id) if callback.from_user else None
    # Fail closed: require an explicit non-empty user allowlist on every tenant.
    return bool(allowed and user_id and user_id in allowed)


@telegram_router.callback_query(F.data.startswith("hitl:"))
async def handle_hitl_callback(callback: CallbackQuery) -> None:
    if not callback.data:
        return
    parts = callback.data.split(":", maxsplit=2)
    if len(parts) != 3:
        await callback.answer("Invalid callback payload.")
        return
    _, action, cid_str = parts
    campaign_id = UUID(cid_str)

    factory = get_session_factory()
    async with factory() as session:
        campaign = await session.get(Campaign, campaign_id)
        if campaign is None:
            await callback.answer("Campaign not found.")
            return
        tenant = await session.get(Tenant, campaign.tenant_id)
        if tenant is None:
            await callback.answer("Tenant not found.")
            return
        if not _is_authorized_telegram_actor(callback, tenant):
            await callback.answer("You are not authorized to approve this campaign.")
            return
        if campaign.status not in ("AWAITING_HITL", "RUNNING"):
            if callback.message and hasattr(callback.message, "edit_reply_markup"):
                try:
                    await callback.message.edit_reply_markup(reply_markup=None)
                except Exception:
                    pass
            await callback.answer(f"Campaign already {campaign.status}.")
            return

        if action == "reject":
            campaign.status = "FAILED"
            await session.commit()
            await resume_campaign_for_session(session, campaign, tenant, "reject")
            await session.refresh(campaign)
            confirmation = format_hitl_confirmation(campaign, "reject")
            if callback.message:
                if hasattr(callback.message, "edit_reply_markup"):
                    try:
                        await callback.message.edit_reply_markup(reply_markup=None)
                    except Exception:
                        pass
                if hasattr(callback.message, "answer"):
                    await callback.message.answer(confirmation)
            await callback.answer("Campaign rejected.")
            return

        campaign.status = "APPROVED"
        await session.commit()
        await resume_campaign_for_session(session, campaign, tenant, "approve")
        await session.refresh(campaign)
        confirmation = format_hitl_confirmation(campaign, "approve")
        if callback.message:
            if hasattr(callback.message, "edit_reply_markup"):
                try:
                    await callback.message.edit_reply_markup(reply_markup=None)
                except Exception:
                    pass
            if hasattr(callback.message, "answer"):
                await callback.message.answer(confirmation)
        toast = "Approved & published!" if campaign.status == "PUBLISHED" else f"Status: {campaign.status}"
        await callback.answer(toast)


@telegram_router.callback_query(F.data.startswith("reply_approve:"))
async def handle_reply_approve_callback(callback: CallbackQuery) -> None:
    if not callback.data:
        return
    reply_id_str = callback.data.split(":", 1)[1]
    reply_id = UUID(reply_id_str)
    factory = get_session_factory()
    async with factory() as session:
        reply = await session.get(CommentReply, reply_id)
        if reply is None or reply.status != "QUEUED":
            await callback.answer("Reply no longer queued.")
            return
        tenant = await session.get(Tenant, reply.tenant_id)
        if tenant is None or not _is_authorized_telegram_actor(callback, tenant):
            await callback.answer("Unauthorized.")
            return
        tok = await session.scalar(
            select(TenantOAuthToken).where(
                TenantOAuthToken.tenant_id == reply.tenant_id,
                TenantOAuthToken.platform == reply.platform,
                TenantOAuthToken.status.in_(["ACTIVE", "EXPIRING_SOON"]),
            )
        )
        pub = PUBLISHERS.get(reply.platform)
        if not tok or not pub or not reply.suggested_reply:
            await callback.answer("Missing OAuth token or suggested text.")
            return
        ext_id = await pub.reply_to_comment(
            reply.comment_id, reply.suggested_reply, decrypt_secret(tok.encrypted_access_token)
        )
        if not ext_id:
            await callback.answer("Platform rejected reply.")
            return
        reply.external_reply_id = ext_id
        reply.status = "SENT"
        await session.commit()
        if callback.message and hasattr(callback.message, "answer"):
            await callback.message.answer(f"Reply sent! External ID: {ext_id}")
        await callback.answer("Reply sent!")


@telegram_router.callback_query(F.data.startswith("trend_draft:"))
async def handle_trend_draft_callback(callback: CallbackQuery) -> None:
    if not callback.data:
        return
    parts = callback.data.split(":", 2)
    if len(parts) != 3:
        await callback.answer("Invalid trend payload.")
        return
    tenant_id = UUID(parts[1])
    idx = int(parts[2])
    factory = get_session_factory()
    async with factory() as session:
        tenant = await session.get(Tenant, tenant_id)
        if tenant is None or not _is_authorized_telegram_actor(callback, tenant):
            await callback.answer("Unauthorized.")
            return
        suggestions = (tenant.domain_profile or {}).get("trend_suggestions") or []
        if idx >= len(suggestions):
            await callback.answer("Trend expired.")
            return
        trend = suggestions[idx]
        camp = Campaign(
            tenant_id=tenant_id,
            raw_seed=trend.get("suggested_seed") or trend.get("title", "Trend breakdown"),
            status="RUNNING",
        )
        session.add(camp)
        await session.commit()
        await session.refresh(camp)
        await enqueue_arq_job("run_campaign_task", str(camp.campaign_id))
        if callback.message and hasattr(callback.message, "answer"):
            await callback.message.answer(
                f"Campaign queued from trend!\nID: {camp.campaign_id}\nTopic: {trend.get('title', '')}"
            )
        await callback.answer("Trend campaign queued!")


def create_telegram_dispatcher() -> Dispatcher:
    dp = Dispatcher()
    dp.include_router(telegram_router)
    return dp


async def run_polling() -> None:
    """Run local long-polling bot for HITL approvals without a public HTTPS webhook."""
    settings = get_settings()
    if not settings.telegram_bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN must be set in .env to run Telegram polling.")
    bot = Bot(token=settings.telegram_bot_token)
    dp = create_telegram_dispatcher()
    logger.info("Starting Telegram HITL bot in local polling mode...")
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(run_polling())
