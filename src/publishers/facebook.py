"""Meta Graph API v21.0 Facebook Page Adapter (Feed, First Comment, 3-Phase Reel, Moderation)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx

from src.publishers.base import (
    BasePublisher,
    PublishResult,
    is_safe_upload_url,
    request_with_retry,
)

GRAPH_BASE_URL = "https://graph.facebook.com/v21.0"


class FacebookPublisher(BasePublisher):
    platform_name = "facebook"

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
        format_type = draft.get("format_type", "page_post")
        body = draft.get("body_copy", "")
        first_comment = draft.get("first_comment")

        if dry_run:
            return PublishResult(
                platform="facebook",
                format_type=format_type,
                idempotency_key=idempotency_key,
                external_post_id=f"dry_run_fb_{idempotency_key[:12]}",
                dry_run=True,
            )

        if format_type == "reel":
            media_assets = draft.get("media_assets", [])
            video_path = media_assets[0]["path"] if media_assets else ""
            wait_for_ready = bool(draft.get("wait_for_ready", True))
            return await self.publish_reel(
                page_id=account_id,
                access_token=access_token,
                description=body,
                video_path=video_path,
                first_comment=first_comment,
                idempotency_key=idempotency_key,
                wait_for_ready=wait_for_ready,
            )

        media_assets = list(draft.get("media_assets") or [])
        has_image_asset = any(
            (
                str(a.get("path", "")).lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
                and Path(a["path"]).exists()
            )
            or (
                str(a.get("mime_type", "")).startswith("image/")
                and str(a.get("public_url", "")).startswith(("http://", "https://"))
            )
            for a in media_assets
        )
        if format_type == "multi_photo" or (format_type == "page_post" and has_image_asset):
            res = await self.publish_multi_photo(
                page_id=account_id,
                access_token=access_token,
                message=body,
                media_assets=media_assets,
                first_comment=first_comment,
                idempotency_key=idempotency_key,
            )
            res.format_type = format_type
            return res

        return await self.publish_feed_post(
            page_id=account_id,
            access_token=access_token,
            message=body,
            first_comment=first_comment,
            format_type=format_type,
            idempotency_key=idempotency_key,
        )

    async def publish_multi_photo(
        self,
        *,
        page_id: str,
        access_token: str,
        message: str,
        media_assets: list[dict[str, Any]],
        first_comment: str | None,
        idempotency_key: str,
    ) -> PublishResult:
        """Upload unpublished photos to /{page_id}/photos then attach them to /{page_id}/feed."""
        close_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=30.0, follow_redirects=False)
        try:
            attached_media: list[dict[str, str]] = []
            for asset in media_assets:
                public_url = asset.get("public_url")
                local_path = asset.get("path")
                if public_url and str(public_url).startswith(("http://", "https://")):
                    photo_resp = await client.post(
                        f"{GRAPH_BASE_URL}/{page_id}/photos",
                        data={
                            "url": str(public_url),
                            "published": "false",
                            "access_token": access_token,
                        },
                    )
                elif local_path and Path(local_path).exists():
                    photo_resp = await client.post(
                        f"{GRAPH_BASE_URL}/{page_id}/photos",
                        data={"published": "false", "access_token": access_token},
                        files={"source": Path(local_path).read_bytes()},
                    )
                else:
                    continue
                photo_resp.raise_for_status()
                photo_id = photo_resp.json().get("id")
                if photo_id:
                    attached_media.append({"media_fbid": str(photo_id)})

            feed_data_payload: dict[str, Any] = {
                "message": message,
                "access_token": access_token,
            }
            if attached_media:
                feed_data_payload["attached_media"] = json.dumps(attached_media)

            feed_resp = await request_with_retry(
                client,
                "POST",
                f"{GRAPH_BASE_URL}/{page_id}/feed",
                data=feed_data_payload,
            )
            feed_resp.raise_for_status()
            feed_data = feed_resp.json()
            post_id = feed_data.get("id", "")

            first_comment_id: str | None = None
            if post_id and first_comment:
                first_comment_id = await self._post_comment(
                    client, post_id, first_comment, access_token
                )

            return PublishResult(
                platform="facebook",
                format_type="multi_photo",
                idempotency_key=idempotency_key,
                external_post_id=post_id,
                first_comment_id=first_comment_id,
                raw_response=feed_data,
            )
        finally:
            if close_client:
                await client.aclose()

    async def publish_feed_post(
        self,
        *,
        page_id: str,
        access_token: str,
        message: str,
        first_comment: str | None,
        format_type: str,
        idempotency_key: str,
    ) -> PublishResult:
        close_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=30.0, follow_redirects=False)
        try:
            feed_resp = await request_with_retry(
                client,
                "POST",
                f"{GRAPH_BASE_URL}/{page_id}/feed",
                data={"message": message, "access_token": access_token},
            )
            feed_resp.raise_for_status()
            feed_data = feed_resp.json()
            post_id = feed_data.get("id", "")

            first_comment_id: str | None = None
            if post_id and first_comment:
                comment_resp = await client.post(
                    f"{GRAPH_BASE_URL}/{post_id}/comments",
                    data={"message": first_comment, "access_token": access_token},
                )
                comment_resp.raise_for_status()
                first_comment_id = comment_resp.json().get("id")

            return PublishResult(
                platform="facebook",
                format_type=format_type,
                idempotency_key=idempotency_key,
                external_post_id=post_id,
                first_comment_id=first_comment_id,
                raw_response=feed_data,
            )
        finally:
            if close_client:
                await client.aclose()

    async def publish_reel(
        self,
        *,
        page_id: str,
        access_token: str,
        description: str,
        video_path: str,
        first_comment: str | None,
        idempotency_key: str,
        poll_interval_seconds: float = 2.0,
        max_poll_attempts: int = 15,
        wait_for_ready: bool = True,
    ) -> PublishResult:
        """Execute 3-phase Reel upload (start -> binary transfer -> finish) and poll ready status."""
        close_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=60.0, follow_redirects=False)
        try:
            # Phase 1: start
            start_resp = await client.post(
                f"{GRAPH_BASE_URL}/{page_id}/video_reels",
                data={"upload_phase": "start", "access_token": access_token},
            )
            start_resp.raise_for_status()
            start_data = start_resp.json()
            video_id = start_data["video_id"]
            upload_url = str(start_data["upload_url"])
            if not is_safe_upload_url(upload_url, resolve_dns=close_client):
                raise ValueError("Refusing to send OAuth credentials to untrusted upload_url.")

            # Phase 2: binary transfer
            path = Path(video_path)
            video_bytes = (
                path.read_bytes()
                if video_path and path.is_file() and path.suffix.lower() in {".mp4", ".mov", ".m4v"}
                else b""
            )
            transfer_resp = await client.post(
                upload_url,
                headers={
                    "Authorization": f"OAuth {access_token}",
                    "offset": "0",
                    "file_size": str(len(video_bytes)),
                },
                content=video_bytes,
            )
            transfer_resp.raise_for_status()

            # Phase 3: finish
            finish_resp = await client.post(
                f"{GRAPH_BASE_URL}/{page_id}/video_reels",
                data={
                    "upload_phase": "finish",
                    "video_id": video_id,
                    "video_state": "PUBLISHED",
                    "description": description,
                    "access_token": access_token,
                },
            )
            finish_resp.raise_for_status()

            if not wait_for_ready:
                return PublishResult(
                    platform="facebook",
                    format_type="reel",
                    idempotency_key=idempotency_key,
                    external_post_id=video_id,
                    raw_response={"video_id": video_id, "processing_pending": True},
                )

            # Poll video status until ready (send token in header rather than URL query params)
            for _ in range(max_poll_attempts):
                status_resp = await client.get(
                    f"{GRAPH_BASE_URL}/{video_id}",
                    params={"fields": "status"},
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                status_resp.raise_for_status()
                video_status = (
                    status_resp.json().get("status", {}).get("video_status")
                )
                if video_status == "ready":
                    break
                await asyncio.sleep(poll_interval_seconds)

            first_comment_id: str | None = None
            if first_comment:
                first_comment_id = await self._post_comment(client, video_id, first_comment, access_token)

            return PublishResult(
                platform="facebook",
                format_type="reel",
                idempotency_key=idempotency_key,
                external_post_id=video_id,
                first_comment_id=first_comment_id,
                raw_response={"video_id": video_id},
            )
        finally:
            if close_client:
                await client.aclose()

    async def _post_comment(
        self,
        client: httpx.AsyncClient,
        target_id: str,
        message: str,
        access_token: str,
    ) -> str | None:
        resp = await client.post(
            f"{GRAPH_BASE_URL}/{target_id}/comments",
            data={"message": message, "access_token": access_token},
        )
        if resp.status_code >= 400:
            return None
        return str(resp.json().get("id") or "") or None

    async def check_reel_ready_and_comment(
        self,
        *,
        video_id: str,
        access_token: str,
        first_comment: str | None = None,
    ) -> tuple[bool, str | None]:
        """Check Meta Reel transcoding status; post first_comment if ready."""
        close_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=20.0)
        try:
            resp = await client.get(
                f"{GRAPH_BASE_URL}/{video_id}",
                params={"fields": "status", "access_token": access_token},
            )
            resp.raise_for_status()
            video_status = resp.json().get("status", {}).get("video_status")
            if video_status != "ready":
                return False, None
            comment_id = (
                await self._post_comment(client, video_id, first_comment, access_token)
                if first_comment
                else None
            )
            return True, comment_id
        finally:
            if close_client:
                await client.aclose()

    async def hide_comment(self, comment_id: str, access_token: str) -> bool:
        close_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=15.0)
        try:
            resp = await client.post(
                f"{GRAPH_BASE_URL}/{comment_id}",
                data={"is_hidden": "true", "access_token": access_token},
            )
            return resp.status_code < 400
        finally:
            if close_client:
                await client.aclose()

    async def reply_to_comment(
        self, comment_id: str, message: str, access_token: str
    ) -> str | None:
        close_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=15.0)
        try:
            resp = await client.post(
                f"{GRAPH_BASE_URL}/{comment_id}/replies",
                data={"message": message, "access_token": access_token},
            )
            if resp.status_code >= 400:
                return None
            return str(resp.json().get("id") or "") or None
        finally:
            if close_client:
                await client.aclose()

    async def fetch_post_metrics(self, post_id: str, access_token: str) -> dict[str, int]:
        close_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=20.0)
        try:
            resp = await client.get(
                f"{GRAPH_BASE_URL}/{post_id}",
                params={
                    "fields": "shares,comments.summary(true),reactions.summary(true),insights.metric(post_impressions)",
                    "access_token": access_token,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            impressions = 0
            for insight in data.get("insights", {}).get("data", []):
                if insight.get("name") == "post_impressions" and insight.get("values"):
                    impressions = int(insight["values"][0].get("value", 0))
            return {
                "impressions": impressions,
                "reactions": int(data.get("reactions", {}).get("summary", {}).get("total_count", 0)),
                "comments": int(data.get("comments", {}).get("summary", {}).get("total_count", 0)),
                "shares": int(data.get("shares", {}).get("count", 0)),
            }
        finally:
            if close_client:
                await client.aclose()
