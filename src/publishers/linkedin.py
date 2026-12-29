"""LinkedIn Posts & Documents/Assets API Adapter."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from src.publishers.base import (
    BasePublisher,
    PublishResult,
    is_safe_upload_url,
    request_with_retry,
)

LINKEDIN_API_BASE = "https://api.linkedin.com/rest"


class LinkedInPublisher(BasePublisher):
    platform_name = "linkedin"

    def __init__(self, http_client: httpx.AsyncClient | None = None) -> None:
        self._client = http_client

    async def publish(
        self,
        *,
        account_id: str,
        access_token: str,
        draft: dict[str, Any],
        idempotency_key: str,
        dry_run: bool = False,
    ) -> PublishResult:
        format_type = draft.get("format_type", "post")
        body = draft.get("body_copy", "")
        if dry_run:
            return PublishResult(
                platform="linkedin",
                format_type=format_type,
                idempotency_key=idempotency_key,
                external_post_id=f"dry_run_li_{idempotency_key[:12]}",
                dry_run=True,
            )

        author_urn = account_id if account_id.startswith("urn:li:") else f"urn:li:person:{account_id}"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "LinkedIn-Version": "202409",
            "X-Restli-Protocol-Version": "2.0.0",
            "Content-Type": "application/json",
        }

        close_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=30.0, follow_redirects=False)
        try:
            payload: dict[str, Any] = {
                "author": author_urn,
                "commentary": body,
                "visibility": "PUBLIC",
                "distribution": {
                    "feedDistribution": "MAIN_FEED",
                    "targetEntities": [],
                    "thirdPartyDistributionChannels": [],
                },
                "lifecycleState": "PUBLISHED",
            }

            # Media / Article / Document handling
            media_assets = draft.get("media_assets", [])
            if format_type == "carousel" and media_assets:
                pdf_path = Path(media_assets[0]["path"])
                if pdf_path.exists() and pdf_path.suffix.lower() == ".pdf":
                    doc_urn = await self._upload_asset(
                        client, headers, author_urn, pdf_path, endpoint="documents", key="document"
                    )
                    if doc_urn:
                        payload["content"] = {"media": {"title": "Carousel", "id": doc_urn}}
            elif format_type == "post" and media_assets:
                img_path = Path(media_assets[0]["path"])
                if img_path.exists() and img_path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
                    img_urn = await self._upload_asset(
                        client, headers, author_urn, img_path, endpoint="images", key="image"
                    )
                    if img_urn:
                        payload["content"] = {"media": {"title": "Visual", "id": img_urn}}
            elif format_type == "article":
                article_url = draft.get("article_url") or (
                    media_assets[0].get("public_url") if media_assets else None
                )
                if article_url and str(article_url).startswith(("http://", "https://")):
                    payload["content"] = {
                        "article": {
                            "source": str(article_url),
                            "title": str(draft.get("title") or body.splitlines()[0][:120]),
                            "description": body[:250],
                        }
                    }

            resp = await request_with_retry(
                client,
                "POST",
                f"{LINKEDIN_API_BASE}/posts",
                headers=headers,
                json=payload,
            )
            resp.raise_for_status()
            post_urn = resp.headers.get("x-restli-id") or resp.json().get("id", "")
            first_comment_id: str | None = None
            first_comment = draft.get("first_comment")
            if post_urn and first_comment:
                first_comment_id = await self.reply_to_comment(
                    post_urn, str(first_comment), access_token
                )
            return PublishResult(
                platform="linkedin",
                format_type=format_type,
                idempotency_key=idempotency_key,
                external_post_id=post_urn,
                first_comment_id=first_comment_id,
            )
        finally:
            if close_client:
                await client.aclose()

    async def _upload_asset(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        author_urn: str,
        asset_path: Path,
        *,
        endpoint: str,
        key: str,
    ) -> str | None:
        init_resp = await client.post(
            f"{LINKEDIN_API_BASE}/{endpoint}?action=initializeUpload",
            headers=headers,
            json={"initializeUploadRequest": {"owner": author_urn}},
        )
        if init_resp.status_code >= 400:
            return None
        val = init_resp.json().get("value", {})
        upload_url = val.get("uploadUrl")
        asset_urn = val.get(key)
        if not upload_url or not asset_urn:
            return None
        if not is_safe_upload_url(str(upload_url), resolve_dns=(self._client is None)):
            raise ValueError("Refusing to send OAuth credentials to untrusted LinkedIn uploadUrl.")
        put_resp = await client.put(
            upload_url,
            content=asset_path.read_bytes(),
            headers={"Authorization": headers["Authorization"]},
        )
        return asset_urn if put_resp.status_code < 400 else None

    async def reply_to_comment(
        self, comment_id: str, message: str, access_token: str
    ) -> str | None:
        headers = {
            "Authorization": f"Bearer {access_token}",
            "LinkedIn-Version": "202409",
            "X-Restli-Protocol-Version": "2.0.0",
            "Content-Type": "application/json",
        }
        close_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=15.0)
        try:
            resp = await client.post(
                f"{LINKEDIN_API_BASE}/socialActions/{comment_id}/comments",
                headers=headers,
                json={"message": {"text": message}},
            )
            if resp.status_code >= 400:
                return None
            return resp.headers.get("x-restli-id") or str(resp.json().get("id") or "") or None
        finally:
            if close_client:
                await client.aclose()

    async def fetch_post_metrics(
        self, post_id: str, access_token: str
    ) -> dict[str, int] | None:
        headers = {
            "Authorization": f"Bearer {access_token}",
            "LinkedIn-Version": "202409",
            "X-Restli-Protocol-Version": "2.0.0",
        }
        close_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=20.0)
        try:
            resp = await client.get(
                f"{LINKEDIN_API_BASE}/socialMetadata/{post_id}",
                headers=headers,
            )
            resp.raise_for_status()
            data = resp.json()
            reaction_sum = sum(
                int(v.get("count", 0))
                for v in (data.get("reactionSummaries") or {}).values()
                if isinstance(v, dict)
            )
            comments = int((data.get("commentSummary") or {}).get("count", 0))
            return {
                "impressions": int(data.get("impressionCount", 0) or 0),
                "reactions": reaction_sum,
                "comments": comments,
                "shares": int(data.get("shareCount", 0) or 0),
            }
        finally:
            if close_client:
                await client.aclose()
