"""Platform deep-link builders for posts and comments so users can reply on the go."""
from __future__ import annotations


def build_post_url(platform: str, external_post_id: str | None) -> str | None:
    """Construct a direct browser/mobile URL for a published post."""
    if not external_post_id:
        return None
    plat = platform.lower()
    if plat == "linkedin":
        return f"https://www.linkedin.com/feed/update/{external_post_id}/"
    if plat == "x":
        return f"https://x.com/i/web/status/{external_post_id}"
    if plat == "facebook":
        return f"https://www.facebook.com/{external_post_id}"
    return None


def build_comment_url(
    platform: str,
    comment_id: str | None,
    external_post_id: str | None = None,
) -> str | None:
    """Construct a direct clickable URL to reply to a specific comment on the go."""
    if not comment_id:
        return build_post_url(platform, external_post_id)
    plat = platform.lower()
    if plat == "x":
        return f"https://x.com/i/web/status/{comment_id}"
    if plat == "facebook":
        if "_" in comment_id:
            post_part, cid_part = comment_id.split("_", 1)
            return f"https://www.facebook.com/{post_part}?comment_id={cid_part}"
        if external_post_id:
            return f"https://www.facebook.com/{external_post_id}?comment_id={comment_id}"
        return f"https://www.facebook.com/{comment_id}"
    if plat == "linkedin":
        if external_post_id:
            return f"https://www.linkedin.com/feed/update/{external_post_id}/?commentUrn={comment_id}"
        if comment_id.startswith("urn:li:comment:(") and "," in comment_id:
            inner = comment_id[len("urn:li:comment:(") :].split(",", 1)[0]
            return f"https://www.linkedin.com/feed/update/{inner}/?commentUrn={comment_id}"
        return f"https://www.linkedin.com/feed/update/{comment_id}/"
    return None
