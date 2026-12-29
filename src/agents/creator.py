"""Creator Agent: Platform-native copywriting, citation linking, and media adapter dispatch."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

from src.agents.json_utils import parse_json_object
from src.agents.social_formatter import format_social_post
from src.agents.state import CampaignState, PlatformDraft
from src.core.config import get_settings
from src.providers.image_provider import extract_metric_highlights
from src.providers.registry import ProviderBundle
from src.providers.storage import AssetStorage

URL_PATTERN = re.compile(r"https?://\S+")


def _move_urls_to_first_comment(body: str, existing_comment: str | None) -> tuple[str, str | None]:
    """Ensure Facebook body copy never contains outbound URLs when first_comment_link=True."""
    urls = URL_PATTERN.findall(body)
    cleaned_body = URL_PATTERN.sub("", body).strip()
    cleaned_body = re.sub(r"\n{3,}", "\n\n", cleaned_body)
    if not urls and existing_comment:
        return cleaned_body, existing_comment
    if urls:
        links_str = " ".join(dict.fromkeys(urls))
        comment = f"{existing_comment.strip()} {links_str}".strip() if existing_comment else f"Reference: {links_str}"
        return cleaned_body, comment
    return cleaned_body, existing_comment


async def run_creator(
    state: CampaignState,
    providers: ProviderBundle,
) -> dict[str, Any]:
    """Generate native drafts and media assets for each selected target platform."""
    selected_targets = state.get("selected_targets", [])
    evidence_ledger = state.get("evidence_ledger", [])
    selected_angle = state.get("selected_angle", {})
    style_dna = state.get("style_dna", {})
    domain_profile = state.get("domain_profile", {})
    rewrite_instructions = state.get("rewrite_instructions", "")
    campaign_id = state.get("campaign_id", "local")

    settings = get_settings()
    tenant_id = state.get("tenant_id", "default")
    assets_root = Path(settings.local_assets_dir) / str(campaign_id)
    storage = AssetStorage()

    archetype = domain_profile.get("archetype", "solo_creator")
    forbidden = style_dna.get("forbidden_phrases", [])
    samples = style_dna.get("few_shot_samples", [])
    voice_profile = style_dna.get("voice_profile") or {}
    voice_note = (
        f"Calibrated Voice Profile: {voice_profile.get('tone_summary', '')} "
        f"Habits: {voice_profile.get('signature_habits', [])}. "
        if isinstance(voice_profile, dict) and voice_profile
        else ""
    )
    all_claim_ids = [item["claim_id"] for item in evidence_ledger]
    evidence_block = "\n".join(
        f"[{item['claim_id']}] {item['statement']} (source: {item.get('source_url') or item.get('proof_artifact_id')})"
        for item in evidence_ledger
    )

    existing_drafts = dict(state.get("drafts") or {})
    failed_draft_keys = set(state.get("failed_draft_keys") or [])
    retry_count = int(state.get("retry_count", 0))

    async def _generate_target(target: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        platform = target["platform"]
        format_type = target["format_type"]
        first_comment_link = target.get("first_comment_link", True)
        draft_key = f"{platform}:{format_type}"

        hooks = selected_angle.get("hook_variants", {}).get(platform, [])
        blueprint = selected_angle.get("blueprints", {}).get(platform, "")

        adaptive_strategy = domain_profile.get("adaptive_strategy") or {}
        adaptive_note = (
            f"Adaptive Strategy Guidance: {adaptive_strategy.get('creator_guidance', '')} "
            if isinstance(adaptive_strategy, dict) and adaptive_strategy.get("creator_guidance")
            else ""
        )

        platform_rules = {
            "linkedin": (
                "Write a complete standalone post of 4-6 short scannable paragraphs (120-250 words). "
                "Place a punchy 1-2 line hook (<180 chars) before a blank line for mobile 'See more' clicks. "
                "Use crisp indentation and double-newline spacing (→ bullets or numbered steps), "
                "1-3 functional emojis (never emoji spam), and NO raw Markdown asterisks (**bold**). "
                "End with a specific engagement-driving question CTA, and return 3-5 niche hashtags in 'hashtags'."
            ),
            "x": (
                "If single_post: strictly < 280 chars including 1-2 hashtags. "
                "If thread: numbered tweets (1/N) with standalone value per tweet, clean line breaks, and 1-2 hashtags at the end."
            ),
            "facebook": (
                "Write a complete narrative post (120-250 words) using concrete EvidenceLedger facts, "
                "airy paragraph spacing, 1-3 natural emojis, a question CTA, and 2-3 niche hashtags. "
                "NEVER include URLs in body_copy; place outbound links in first_comment."
            ),
        }[platform]

        system_prompt = (
            "You are the Creator Agent. Write native social copy grounded STRICTLY in the EvidenceLedger. "
            f"Voice archetype: {archetype}. {voice_note}Never use forbidden phrases: {forbidden}. "
            f"Platform formatting & reach rule: {platform_rules} "
            f"{adaptive_note}"
            "You MUST incorporate all concrete numbers, configurations, and metrics from EvidenceLedger directly in body_copy. "
            "Never write vague teasers ('In this post we explore', 'Read more') or hype ('Discover how', 'Unlock the secret', 'Revolutionize'). "
            "Include cited_claim_ids referencing the evidence claim IDs used, and an image_prompt describing a crisp visual card/chart. "
            'Return JSON: {"body_copy": "...", "hashtags": ["#Tag1", "#Tag2"], "first_comment": null, "thread_items": [], '
            '"cited_claim_ids": ["C1"], "image_prompt": "...", "mermaid_diagram": null, "carousel_slides": [], "voiceover_script": null}'
        )
        user_prompt = (
            f"Target: {platform} ({format_type})\n"
            f"Thesis: {selected_angle.get('thesis', state['raw_seed'])}\n"
            f"Hooks: {hooks}\n"
            f"Blueprint: {blueprint}\n"
            f"Few-shot style samples: {samples[:3]}\n"
            f"EvidenceLedger:\n{evidence_block}\n"
            f"Rewrite instructions (if retry): {rewrite_instructions}"
        )

        response = await providers.llm.generate("creator", system_prompt, user_prompt, temperature=0.5)
        parsed = parse_json_object(response.content)

        body_copy = str(parsed.get("body_copy") or response.content).strip()
        first_comment = parsed.get("first_comment")
        raw_hashtags = parsed.get("hashtags") if isinstance(parsed.get("hashtags"), list) else None
        thread_items = [str(t)[:280] for t in parsed.get("thread_items", []) if t]
        cited_ids = [
            cid for cid in parsed.get("cited_claim_ids", []) if cid in all_claim_ids
        ] or all_claim_ids[:2]

        # Enforce Facebook first-comment outbound link policy BEFORE formatting
        if platform == "facebook" and first_comment_link:
            body_copy, first_comment = _move_urls_to_first_comment(body_copy, first_comment)

        # Normalize spacing, mobile indentation, Markdown cleanup, and hashtag footer
        body_copy, normalized_hashtags = format_social_post(
            body_copy,
            platform=platform,
            format_type=format_type,
            explicit_hashtags=[str(h) for h in raw_hashtags] if raw_hashtags else None,
            topic_seed=selected_angle.get("thesis") or state["raw_seed"],
            vertical=str(domain_profile.get("vertical", "")),
        )

        # Ensure at least one visual/media asset per post to maximize reach (unless disabled)
        attach_images = True
        if isinstance(domain_profile.get("platform_rules"), dict):
            attach_images = bool(domain_profile["platform_rules"].get("attach_images", True))

        media_assets: list[dict[str, Any]] = []
        if format_type == "carousel":
            slides = parsed.get("carousel_slides") or [
                selected_angle.get("thesis", state["raw_seed"]),
                *[item["statement"] for item in evidence_ledger[:4]],
            ]
            img_res = await providers.image.render_carousel(
                title=selected_angle.get("thesis", state["raw_seed"])[:80],
                slides=[str(s) for s in slides],
                output_dir=assets_root / draft_key.replace(":", "_"),
            )
            obj_key = f"tenants/{tenant_id}/campaigns/{campaign_id}/{draft_key.replace(':', '_')}/{Path(img_res.file_path).name}"
            public_url = img_res.public_url or storage.upload_file(img_res.file_path, obj_key, img_res.mime_type)
            media_assets.append(
                {
                    "type": img_res.format_type,
                    "path": img_res.file_path,
                    "mime_type": img_res.mime_type,
                    "public_url": public_url,
                }
            )
        elif format_type == "reel":
            vo_script = str(parsed.get("voiceover_script") or body_copy[:500])
            vid_res = await providers.video.render_reel(
                voiceover_script=vo_script,
                visual_query=state["raw_seed"][:60],
                output_dir=assets_root / draft_key.replace(":", "_"),
            )
            obj_key = f"tenants/{tenant_id}/campaigns/{campaign_id}/{draft_key.replace(':', '_')}/{Path(vid_res.file_path).name}"
            public_url = vid_res.public_url or storage.upload_file(vid_res.file_path, obj_key, "video/mp4")
            media_assets.append(
                {
                    "type": "video/mp4",
                    "path": vid_res.file_path,
                    "public_url": public_url,
                    "width": vid_res.width,
                    "height": vid_res.height,
                    "duration_seconds": vid_res.duration_seconds,
                }
            )
        elif format_type in ("post", "article") and parsed.get("mermaid_diagram"):
            img_res = await providers.image.render_diagram(
                title=selected_angle.get("thesis", state["raw_seed"])[:80],
                mermaid_code=str(parsed["mermaid_diagram"]),
                output_dir=assets_root / draft_key.replace(":", "_"),
            )
            obj_key = f"tenants/{tenant_id}/campaigns/{campaign_id}/{draft_key.replace(':', '_')}/{Path(img_res.file_path).name}"
            public_url = img_res.public_url or storage.upload_file(img_res.file_path, obj_key, img_res.mime_type)
            media_assets.append(
                {
                    "type": img_res.format_type,
                    "path": img_res.file_path,
                    "mime_type": img_res.mime_type,
                    "public_url": public_url,
                }
            )
        elif attach_images:
            metric_tiles = extract_metric_highlights(
                [str(item.get("statement", "")) for item in evidence_ledger]
            )
            metric_fn = getattr(providers.image, "render_metric_card", None)
            if (
                metric_tiles
                and callable(metric_fn)
                and not getattr(providers.image, "prefer_web_search", False)
            ):
                img_res = await metric_fn(
                    selected_angle.get("thesis", state["raw_seed"])[:110],
                    metric_tiles,
                    assets_root / draft_key.replace(":", "_"),
                )
            else:
                visual_prompt = str(
                    parsed.get("image_prompt")
                    or selected_angle.get("thesis")
                    or state["raw_seed"]
                )[:160]
                img_res = await providers.image.generate_editorial_image(
                    visual_prompt,
                    output_dir=assets_root / draft_key.replace(":", "_"),
                )
            obj_key = f"tenants/{tenant_id}/campaigns/{campaign_id}/{draft_key.replace(':', '_')}/{Path(img_res.file_path).name}"
            public_url = img_res.public_url or storage.upload_file(img_res.file_path, obj_key, img_res.mime_type)
            media_assets.append(
                {
                    "type": img_res.format_type,
                    "path": img_res.file_path,
                    "mime_type": img_res.mime_type,
                    "public_url": public_url,
                    "source": getattr(img_res, "source", "generated"),
                }
            )

        draft = PlatformDraft(
            platform=platform,
            format_type=format_type,
            hook_variants=[str(h) for h in hooks],
            body_copy=body_copy,
            first_comment=first_comment,
            thread_items=thread_items,
            hashtags=normalized_hashtags,
            media_assets=media_assets,
            cited_claim_ids=cited_ids,
        )
        return draft_key, draft.model_dump()

    drafts: dict[str, dict[str, Any]] = {}
    targets_to_generate: list[dict[str, Any]] = []
    for target in selected_targets:
        draft_key = f"{target['platform']}:{target['format_type']}"
        if (
            retry_count > 0
            and failed_draft_keys
            and draft_key not in failed_draft_keys
            and draft_key in existing_drafts
        ):
            drafts[draft_key] = existing_drafts[draft_key]
        else:
            targets_to_generate.append(target)

    if targets_to_generate:
        generated = await asyncio.gather(*[_generate_target(t) for t in targets_to_generate])
        for draft_key, payload in generated:
            drafts[draft_key] = payload

    return {
        "drafts": drafts,
        "usd_spent": providers.finops.campaign_usd_spent,
    }
