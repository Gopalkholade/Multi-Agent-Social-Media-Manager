"""Brand Voice & Style Calibration Agent: extracts style_dna traits from example posts."""
from __future__ import annotations

import re
from typing import Any

from src.agents.json_utils import parse_json_object
from src.providers.registry import ProviderBundle

_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F6FF"
    "\U0001F900-\U0001FAFF"
    "\u2600-\u27BF"
    "]+"
)
_TAG_RE = re.compile(r"#([A-Za-z][A-Za-z0-9_]{1,39})")


async def calibrate_voice_from_samples(
    samples: list[str],
    providers: ProviderBundle | None = None,
) -> dict[str, Any]:
    """Analyze user-supplied writing samples into deterministic + LLM-distilled style_dna traits."""
    cleaned = [s.strip() for s in samples if s and s.strip()]
    if not cleaned:
        raise ValueError("Provide at least one non-empty post sample to calibrate voice.")

    word_counts = [len(s.split()) for s in cleaned]
    para_counts = [len([p for p in s.split("\n\n") if p.strip()]) for s in cleaned]
    emoji_counts = [sum(len(e) for e in _EMOJI_RE.findall(s)) for s in cleaned]
    tag_counts = [len(_TAG_RE.findall(s)) for s in cleaned]
    uses_bullets = any(re.search(r"^\s*([•→\-*]|\d+\.)", s, re.MULTILINE) for s in cleaned)
    uses_question_cta = sum(1 for s in cleaned if "?" in s[-220:]) >= max(1, len(cleaned) // 2)

    profile: dict[str, Any] = {
        "avg_words": round(sum(word_counts) / len(word_counts), 1),
        "avg_paragraphs": round(sum(para_counts) / len(para_counts), 1),
        "avg_emojis": round(sum(emoji_counts) / len(emoji_counts), 1),
        "avg_hashtags": round(sum(tag_counts) / len(tag_counts), 1),
        "uses_indented_bullets": uses_bullets,
        "uses_question_cta": uses_question_cta,
        "tone_summary": "Direct, practitioner-focused, concise mobile formatting.",
        "signature_habits": [],
    }

    if providers is not None:
        try:
            resp = await providers.llm.generate(
                "formatter",
                "You analyze a creator's top posts and distill their voice profile as JSON: "
                '{"tone_summary": "...", "signature_habits": ["..."], "avoid_phrases": ["..."]}',
                "Sample posts:\n\n" + "\n---\n".join(cleaned[:8]),
                temperature=0.1,
            )
            parsed = parse_json_object(resp.content)
            if parsed.get("tone_summary"):
                profile["tone_summary"] = str(parsed["tone_summary"])
            if isinstance(parsed.get("signature_habits"), list):
                profile["signature_habits"] = [str(x) for x in parsed["signature_habits"][:5]]
            if isinstance(parsed.get("avoid_phrases"), list):
                profile["suggested_forbidden"] = [str(x) for x in parsed["avoid_phrases"][:8]]
        except Exception:
            pass

    return {
        "few_shot_samples": cleaned[:6],
        "voice_profile": profile,
    }
