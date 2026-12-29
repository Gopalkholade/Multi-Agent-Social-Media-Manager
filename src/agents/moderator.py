"""Moderator Agent: Pre-publish brand safety/ToS scan & post-publish comment classification."""
from __future__ import annotations

import re
from enum import StrEnum
from typing import Any

from src.agents.json_utils import parse_json_object
from src.agents.state import CampaignState, ModeratorReport
from src.providers.registry import ProviderBundle


class CommentCategory(StrEnum):
    SPAM_TOXIC = "SPAM_TOXIC"
    QUESTION = "QUESTION"
    PRAISE = "PRAISE"


TOXIC_PATTERNS = re.compile(
    r"\b(hate speech|kill yourself|slur|scam link|dm me for crypto|whatsapp me \+)\b",
    re.IGNORECASE,
)


async def run_moderator(
    state: CampaignState,
    providers: ProviderBundle,
) -> dict[str, Any]:
    """Pre-publish brand safety and platform ToS scan."""
    drafts = state.get("drafts", {})
    gate_reports = dict(state.get("gate_reports") or {})
    flagged: list[str] = []

    for key, draft in drafts.items():
        body = str(draft.get("body_copy", ""))
        if TOXIC_PATTERNS.search(body):
            flagged.append(f"Unsafe or spammy language detected in {key}.")

    if drafts and not flagged:
        system_prompt = (
            "You are the Moderator Agent. Scan drafts for toxicity, hate speech, harassment, or platform ToS violations. "
            'Return JSON: {"passed": true|false, "flagged_reasons": ["..."]}'
        )
        response = await providers.llm.generate(
            "moderator",
            system_prompt,
            f"Drafts: {drafts}",
            temperature=0.0,
        )
        parsed = parse_json_object(response.content)
        if parsed and parsed.get("passed") is False:
            flagged.extend(str(r) for r in parsed.get("flagged_reasons", ["Policy violation"]))

    report = ModeratorReport(
        passed=len(flagged) == 0,
        flagged_reasons=flagged,
    )
    gate_reports["moderator"] = report.model_dump()

    return {
        "gate_reports": gate_reports,
        "usd_spent": providers.finops.campaign_usd_spent,
    }


async def classify_incoming_comment(
    comment_text: str,
    providers: ProviderBundle,
) -> dict[str, Any]:
    """Classify post-publish webhook comments into SPAM_TOXIC, QUESTION, or PRAISE."""
    if TOXIC_PATTERNS.search(comment_text) or "http://" in comment_text or "https://" in comment_text:
        return {
            "category": CommentCategory.SPAM_TOXIC.value,
            "action": "AUTO_HIDE",
            "suggested_reply": None,
        }

    system_prompt = (
        "Classify the social media comment into SPAM_TOXIC, QUESTION, or PRAISE. "
        "If QUESTION, draft a concise helpful reply. "
        'Return JSON: {"category": "SPAM_TOXIC|QUESTION|PRAISE", "suggested_reply": "...|null"}'
    )
    response = await providers.llm.generate("moderator", system_prompt, comment_text, temperature=0.2)
    parsed = parse_json_object(response.content)

    category = str(parsed.get("category") or "").upper()
    if category not in {c.value for c in CommentCategory}:
        category = (
            CommentCategory.QUESTION.value
            if "?" in comment_text
            else CommentCategory.PRAISE.value
        )

    action = "AUTO_HIDE" if category == CommentCategory.SPAM_TOXIC.value else (
        "HITL_REPLY_QUEUE" if category == CommentCategory.QUESTION.value else "NONE"
    )
    return {
        "category": category,
        "action": action,
        "suggested_reply": parsed.get("suggested_reply"),
    }
