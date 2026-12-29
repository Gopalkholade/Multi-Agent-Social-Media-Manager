"""Social post copy formatting, indentation, emoji restraint, hashtag optimization, and post metrics."""
from __future__ import annotations

import re
from typing import Any

_BOLD_RE = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.+)$", re.MULTILINE)
_BULLET_RE = re.compile(r"^([ \t]*)[-*]\s+(.+)$", re.MULTILINE)
_HASHTAG_RE = re.compile(r"(?<!\w)#([A-Za-z][A-Za-z0-9_]{1,39})")
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F6FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA70-\U0001FAFF"
    "\u2600-\u27BF"
    "]+"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")
_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
        "not", "you", "your", "how", "why", "what", "when", "where", "which", "about",
        "into", "can", "will", "just", "than", "then", "them", "they", "have", "has",
        "their", "more", "most", "using", "used", "without", "within", "over",
    }
)

HASHTAG_LIMITS: dict[str, int] = {
    "linkedin": 5,
    "facebook": 3,
    "x": 2,
}


def strip_markdown_artifacts(text: str) -> str:
    """Convert raw Markdown (**bold**, ### heading, - bullets) into clean social-native text."""
    cleaned = _BOLD_RE.sub(lambda m: m.group(1) or m.group(2) or "", text)
    cleaned = _HEADING_RE.sub(lambda m: f"\n{m.group(1).strip()}", cleaned)
    cleaned = cleaned.replace("`", "")

    def _bullet_sub(match: re.Match[str]) -> str:
        indent = match.group(1)
        item = match.group(2).strip()
        prefix = "  • " if len(indent) >= 2 else "→ "
        return f"{prefix}{item}"

    cleaned = _BULLET_RE.sub(_bullet_sub, cleaned)
    return cleaned


def apply_mobile_spacing(text: str, platform: str) -> str:
    """Format paragraphs with airy mobile breaks and indented sub-points for LinkedIn/Facebook."""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    normalized = "\n".join(lines).strip()
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)

    if platform not in ("linkedin", "facebook"):
        return normalized

    # Split dense paragraphs (> 280 chars) into scannable 1-2 sentence blocks
    blocks: list[str] = []
    for block in normalized.split("\n\n"):
        stripped = block.strip()
        if not stripped:
            continue
        if (
            len(stripped) > 280
            and "\n" not in stripped
            and not stripped.startswith(("→", "•", "1.", "2.", "3."))
        ):
            sentences = _SENTENCE_SPLIT_RE.split(stripped)
            chunk: list[str] = []
            for sent in sentences:
                chunk.append(sent)
                if len(" ".join(chunk)) >= 140:
                    blocks.append(" ".join(chunk))
                    chunk = []
            if chunk:
                blocks.append(" ".join(chunk))
        else:
            blocks.append(stripped)

    return re.sub(r"\n{3,}", "\n\n", "\n\n".join(blocks)).strip()


def normalize_hashtags(
    body: str,
    explicit_hashtags: list[str] | None,
    *,
    platform: str,
    topic_seed: str = "",
    vertical: str = "",
) -> tuple[str, list[str]]:
    """Extract, deduplicate, and place reach-optimized hashtags cleanly at the post footer."""
    limit = HASHTAG_LIMITS.get(platform, 3)

    inline_tags = _HASHTAG_RE.findall(body)
    # Remove trailing hashtag-only footer lines so we can re-place a clean single footer
    lines = body.rstrip().splitlines()
    while lines and lines[-1].strip() and all(
        tok.startswith("#") for tok in lines[-1].strip().split()
    ):
        lines.pop()
    body_without_footer = "\n".join(lines).rstrip()

    # Keep ad/disclosure tags (#Ad, #Sponsored) untouched if present
    candidates: list[str] = []
    seen_lower: set[str] = set()

    def _add_tag(raw: str) -> None:
        cleaned = re.sub(r"[^A-Za-z0-9_]", "", raw.lstrip("#"))
        if not cleaned or len(cleaned) < 2:
            return
        lower = cleaned.lower()
        if lower in seen_lower:
            return
        seen_lower.add(lower)
        formatted = cleaned if any(c.isupper() for c in cleaned) else cleaned.capitalize()
        candidates.append(f"#{formatted}")

    for tag in explicit_hashtags or []:
        _add_tag(str(tag))
    for tag in inline_tags:
        _add_tag(tag)

    # Derive niche topic tags up to platform target (at least 3 on LinkedIn, 2 on FB/X when seed given)
    desired_min = 3 if platform == "linkedin" else (2 if platform == "facebook" else 1)
    if len(candidates) < desired_min and (topic_seed or vertical):
        for raw_word in f"{vertical} {topic_seed}".split():
            token = re.sub(r"[^A-Za-z0-9]", "", raw_word)
            if len(token) >= 4 and token.lower() not in _STOPWORDS:
                _add_tag(token)
                if len(candidates) >= desired_min:
                    break

    final_tags = candidates[:limit]
    return body_without_footer, final_tags


def format_social_post(
    body_copy: str,
    *,
    platform: str,
    format_type: str,
    explicit_hashtags: list[str] | None = None,
    topic_seed: str = "",
    vertical: str = "",
) -> tuple[str, list[str]]:
    """Apply platform spacing, indentation, Markdown cleanup, and hashtag footer formatting."""
    cleaned = strip_markdown_artifacts(body_copy)
    spaced = apply_mobile_spacing(cleaned, platform=platform)
    body_core, final_tags = normalize_hashtags(
        spaced,
        explicit_hashtags,
        platform=platform,
        topic_seed=topic_seed,
        vertical=vertical,
    )

    footer = " ".join(final_tags)
    if platform == "x" and format_type == "single_post":
        if footer:
            max_body = 278 - len(footer) - 2
            if max_body >= 80:
                trimmed = (
                    body_core[: max_body - 3].rstrip() + "..."
                    if len(body_core) > max_body
                    else body_core
                )
                return f"{trimmed}\n\n{footer}", final_tags
        if len(body_core) > 275:
            body_core = body_core[:272].rstrip() + "..."
        return body_core, final_tags

    if footer:
        return f"{body_core}\n\n{footer}".strip(), final_tags
    return body_core, final_tags


def analyze_formatting_metrics(body: str) -> dict[str, Any]:
    """Compute structural quality & reach signals for a draft or published post."""
    hashtags = _HASHTAG_RE.findall(body)
    emojis = _EMOJI_RE.findall(body)
    paragraphs = [p for p in body.split("\n\n") if p.strip()]
    first_line = body.splitlines()[0].strip() if body.splitlines() else ""
    has_question_cta = "?" in body[-260:] if body else False
    has_indented_bullets = bool(re.search(r"^([ \t]*[•→]|\d+\.)", body, re.MULTILINE))
    has_raw_markdown = bool(_BOLD_RE.search(body) or _HEADING_RE.search(body))
    return {
        "word_count": len(body.split()),
        "char_count": len(body),
        "paragraph_count": len(paragraphs),
        "hook_length": len(first_line),
        "hashtag_count": len(hashtags),
        "emoji_count": sum(len(e) for e in emojis),
        "has_question_cta": has_question_cta,
        "has_indented_bullets": has_indented_bullets,
        "has_raw_markdown": has_raw_markdown,
    }
