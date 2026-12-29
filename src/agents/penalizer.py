"""Penalizer Agent: Scores hook strength, style DNA, formatting rules; enforces >= 8.0/10."""
from __future__ import annotations

import re
from typing import Any

from src.agents.json_utils import parse_json_object
from src.agents.social_formatter import analyze_formatting_metrics
from src.agents.state import CampaignState, PenalizerDeduction, PenalizerReport
from src.core.config import get_settings
from src.providers.registry import ProviderBundle

URL_PATTERN = re.compile(r"https?://\S+")


async def run_penalizer(
    state: CampaignState,
    providers: ProviderBundle,
) -> dict[str, Any]:
    """Score drafts from 10.0 with deterministic + LLM deductions. Pass threshold >= 8.0."""
    settings = get_settings()
    drafts = state.get("drafts", {})
    style_dna = state.get("style_dna", {})
    forbidden_phrases = [str(p).lower() for p in style_dna.get("forbidden_phrases", [])]
    gate_reports = dict(state.get("gate_reports") or {})

    score = 10.0
    deductions: list[PenalizerDeduction] = []

    for key, draft in drafts.items():
        platform = draft.get("platform", "")
        format_type = draft.get("format_type", "")
        body = str(draft.get("body_copy", ""))
        lower_body = body.lower()

        # 1. Forbidden phrases (-1.5)
        matched_forbidden = [p for p in forbidden_phrases if p and p in lower_body]
        if matched_forbidden:
            score -= 1.5
            deductions.append(
                PenalizerDeduction(
                    platform=key,
                    reason=f"Forbidden phrases detected: {matched_forbidden}",
                    points=1.5,
                )
            )

        # 2. Outbound link in Facebook post body (-2.0)
        if platform == "facebook" and URL_PATTERN.search(body):
            score -= 2.0
            deductions.append(
                PenalizerDeduction(
                    platform=key,
                    reason="Outbound URL found in Facebook post body instead of first_comment.",
                    points=2.0,
                )
            )

        # 3. Exceeding platform length limits (-2.0)
        if platform == "x" and format_type == "single_post" and len(body) > 280:
            score -= 2.0
            deductions.append(
                PenalizerDeduction(
                    platform=key,
                    reason=f"X single_post exceeds 280 chars ({len(body)} chars).",
                    points=2.0,
                )
            )

        # 4. Weak opening hook check (-2.0)
        first_line = body.splitlines()[0].strip() if body.splitlines() else ""
        if len(first_line) < 12 or first_line.lower().startswith(("in today's", "welcome to", "hello everyone")):
            score -= 2.0
            deductions.append(
                PenalizerDeduction(
                    platform=key,
                    reason="Weak opening hook.",
                    points=2.0,
                )
            )

        # 5. Hashtag stuffing (> 6 tags) or unstripped Markdown on LinkedIn/Facebook
        fmt_metrics = analyze_formatting_metrics(body)
        if fmt_metrics["hashtag_count"] > 6:
            score -= 1.0
            deductions.append(
                PenalizerDeduction(
                    platform=key,
                    reason=f"Excessive hashtags ({fmt_metrics['hashtag_count']} > 6); keep 3-5 niche tags.",
                    points=1.0,
                )
            )
        if fmt_metrics["has_raw_markdown"]:
            score -= 0.5
            deductions.append(
                PenalizerDeduction(
                    platform=key,
                    reason="Raw Markdown syntax (**bold** / # heading) detected in social copy.",
                    points=0.5,
                )
            )

    # 5. LLM check for low information gain (-2.5) if score still passes
    if drafts and score >= settings.penalizer_pass_threshold:
        system_prompt = (
            "You are the Penalizer Agent. Evaluate drafts strictly for information gain and specificity. "
            "Set low_info_gain=true ONLY if a draft is vague filler with no concrete numbers, configurations, "
            "or specific actionable takeaways. If the draft cites concrete metrics/parameters grounded in "
            "EvidenceLedger (remember Creator must NOT invent claims outside EvidenceLedger), set low_info_gain=false. "
            'Return JSON: {"low_info_gain": true|false, "reason": "..."}'
        )
        response = await providers.llm.generate(
            "penalizer",
            system_prompt,
            f"EvidenceLedger: {state.get('evidence_ledger', [])}\n\nDrafts: {drafts}",
            temperature=0.0,
        )
        parsed = parse_json_object(response.content)
        if parsed.get("low_info_gain") is True:
            score -= 2.5
            deductions.append(
                PenalizerDeduction(
                    platform="all",
                    reason=str(parsed.get("reason") or "Low information gain / generic filler."),
                    points=2.5,
                )
            )

    score = max(0.0, round(score, 2))
    passed = score >= settings.penalizer_pass_threshold
    feedback = (
        f"Score {score}/10 meets threshold."
        if passed
        else f"Score {score}/10 < {settings.penalizer_pass_threshold}. Fix: "
        + "; ".join(f"{d.platform}: {d.reason} (-{d.points})" for d in deductions)
    )

    report = PenalizerReport(
        score=score,
        passed=passed,
        deductions=deductions,
        feedback=feedback,
    )
    gate_reports["penalizer"] = report.model_dump()

    return {
        "gate_reports": gate_reports,
        "usd_spent": providers.finops.campaign_usd_spent,
    }
