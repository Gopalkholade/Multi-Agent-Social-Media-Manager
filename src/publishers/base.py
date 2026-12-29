"""Base publisher interface and PostgreSQL ON CONFLICT idempotency guard."""
from __future__ import annotations

import asyncio
import ipaddress
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

import httpx
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import compute_idempotency_key
from src.db.models import PublishedPost
from src.providers.search_provider import is_safe_public_url

SAFE_PUBLISH_MEDIA_EXTENSIONS = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf", ".mp4", ".mov", ".m4v"}
)


def is_safe_upload_url(url: str, *, resolve_dns: bool = True) -> bool:
    """Verify a vendor-returned upload URL is HTTPS and not targeting loopback/private hosts."""
    try:
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        host = parsed.hostname.lower()
        if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
            return False
        try:
            if not ipaddress.ip_address(host).is_global:
                return False
        except ValueError:
            pass
    except ValueError:
        return False
    return is_safe_public_url(url) if resolve_dns else True


def sanitize_campaign_media_assets(
    media_assets: list[dict[str, Any]] | None,
    campaign_id: UUID | str,
    assets_dir: str | Path,
) -> list[dict[str, Any]]:
    """Strip unsafe public URLs and any local paths escaping the campaign asset directory."""
    allowed_dir = (Path(assets_dir) / str(campaign_id)).resolve()
    cleaned: list[dict[str, Any]] = []
    for raw_asset in media_assets or []:
        if not isinstance(raw_asset, dict):
            continue
        asset = dict(raw_asset)
        raw_path = asset.get("path")
        if raw_path:
            try:
                resolved = Path(str(raw_path)).resolve()
                if (
                    not resolved.is_relative_to(allowed_dir)
                    or not resolved.is_file()
                    or resolved.suffix.lower() not in SAFE_PUBLISH_MEDIA_EXTENSIONS
                ):
                    asset.pop("path", None)
            except (OSError, ValueError):
                asset.pop("path", None)
        raw_url = asset.get("public_url")
        if raw_url:
            url_str = str(raw_url)
            if not (url_str.startswith(("http://", "https://")) and is_safe_public_url(url_str)):
                asset.pop("public_url", None)
        if asset.get("path") or asset.get("public_url"):
            cleaned.append(asset)
    return cleaned


@dataclass
class PublishResult:
    platform: str
    format_type: str
    idempotency_key: str
    external_post_id: str | None = None
    first_comment_id: str | None = None
    skipped_duplicate: bool = False
    dry_run: bool = False
    raw_response: dict[str, Any] | None = None


async def claim_idempotency_slot(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    campaign_id: UUID,
    platform: str,
    format_type: str,
    published_copy: str,
    content_embedding: list[float] | None = None,
) -> tuple[str, UUID | None]:
    """Insert into published_posts with ON CONFLICT (idempotency_key) DO NOTHING.

    Returns (idempotency_key, post_id) if newly claimed, or (idempotency_key, None) if already claimed.
    """
    key = compute_idempotency_key(tenant_id, campaign_id, platform)
    dialect_name = session.bind.dialect.name if session.bind is not None else "sqlite"

    if dialect_name == "postgresql":
        new_id = uuid4()
        stmt = (
            pg_insert(PublishedPost)
            .values(
                post_id=new_id,
                tenant_id=tenant_id,
                campaign_id=campaign_id,
                platform=platform,
                format_type=format_type,
                idempotency_key=key,
                published_copy=published_copy,
                content_embedding=content_embedding,
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(PublishedPost.post_id)
        )
        res = await session.execute(stmt)
        claimed_id = res.scalar_one_or_none()
        await session.commit()
        return key, claimed_id

    existing = await session.scalar(
        select(PublishedPost.post_id).where(PublishedPost.idempotency_key == key)
    )
    if existing is not None:
        return key, None

    post = PublishedPost(
        tenant_id=tenant_id,
        campaign_id=campaign_id,
        platform=platform,
        format_type=format_type,
        idempotency_key=key,
        published_copy=published_copy,
        content_embedding=content_embedding,
    )
    session.add(post)
    await session.commit()
    return key, post.post_id


async def release_idempotency_slot(session: AsyncSession, post_id: UUID) -> None:
    """Delete a claimed slot after a failed publish so the draft can be retried."""
    await session.execute(delete(PublishedPost).where(PublishedPost.post_id == post_id))
    await session.commit()


async def update_published_external_id(
    session: AsyncSession,
    post_id: UUID,
    external_post_id: str,
) -> None:
    await session.execute(
        update(PublishedPost)
        .where(PublishedPost.post_id == post_id)
        .values(external_post_id=external_post_id)
    )
    await session.commit()


class BasePublisher(ABC):
    platform_name: str = ""

    @abstractmethod
    async def publish(
        self,
        *,
        account_id: str,
        access_token: str,
        draft: dict[str, Any],
        idempotency_key: str,
        dry_run: bool = False,
    ) -> PublishResult:
        raise NotImplementedError

    async def reply_to_comment(
        self, comment_id: str, message: str, access_token: str
    ) -> str | None:
        return None

    async def fetch_post_metrics(
        self, post_id: str, access_token: str
    ) -> dict[str, int] | None:
        return None


async def request_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_attempts: int = 3,
    base_delay: float = 0.25,
    **kwargs: Any,
) -> httpx.Response:
    """Execute an HTTP request retrying transient 429/5xx or transport errors."""
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            resp = await client.request(method, url, **kwargs)
            if resp.status_code not in (429, 500, 502, 503, 504) or attempt == max_attempts - 1:
                return resp
            retry_after = resp.headers.get("Retry-After")
            delay = min(float(retry_after), 5.0) if retry_after and retry_after.isdigit() else base_delay * (2**attempt)
        except httpx.TransportError as exc:
            last_exc = exc
            if attempt == max_attempts - 1:
                raise
            delay = base_delay * (2**attempt)
        await asyncio.sleep(delay)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("request_with_retry exited unexpectedly")
