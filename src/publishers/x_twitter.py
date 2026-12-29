"""X (Twitter) API v2 Single Post & Thread Publisher."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from src.publishers.base import BasePublisher, PublishResult, request_with_retry

X_TWEETS_URL = "https://api.twitter.com/2/tweets"
X_MEDIA_UPLOAD_URL = "https://upload.twitter.com/1.1/media/upload.json"


class XTwitterPublisher(BasePublisher):
    platform_name = "x"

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
        format_type = draft.get("format_type", "single_post")
        body = draft.get("body_copy", "")
        thread_items: list[str] = list(draft.get("thread_items") or [])

        if dry_run:
            return PublishResult(
                platform="x",
                format_type=format_type,
                idempotency_key=idempotency_key,
                external_post_id=f"dry_run_x_{idempotency_key[:12]}",
                dry_run=True,
            )

        headers = {"Authorization": f"Bearer {access_token}"}
        tweets = thread_items if (format_type == "thread" and thread_items) else [body[:280]]
        media_assets = list(draft.get("media_assets") or [])

        close_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=30.0, follow_redirects=False)
        try:
            uploaded_media_id: str | None = None
            for asset in media_assets:
                local_path = asset.get("path")
                if (
                    local_path
                    and Path(local_path).exists()
                    and Path(local_path).suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
                ):
                    try:
                        m_resp = await client.post(
                            X_MEDIA_UPLOAD_URL,
                            headers=headers,
                            files={"media": Path(local_path).read_bytes()},
                        )
                        if m_resp.status_code < 400:
                            mid = m_resp.json().get("media_id_string") or m_resp.json().get("media_id")
                            if mid:
                                uploaded_media_id = str(mid)
                                break
                    except Exception:
                        pass

            root_id: str | None = None
            prev_id: str | None = None
            for idx, tweet_text in enumerate(tweets):
                payload: dict[str, Any] = {"text": tweet_text[:280]}
                if idx == 0 and uploaded_media_id:
                    payload["media"] = {"media_ids": [uploaded_media_id]}
                if prev_id:
                    payload["reply"] = {"in_reply_to_tweet_id": prev_id}
                resp = await request_with_retry(
                    client,
                    "POST",
                    X_TWEETS_URL,
                    headers=headers,
                    json=payload,
                )
                resp.raise_for_status()
                tweet_id = resp.json()["data"]["id"]
                if idx == 0:
                    root_id = tweet_id
                prev_id = tweet_id

            return PublishResult(
                platform="x",
                format_type=format_type,
                idempotency_key=idempotency_key,
                external_post_id=root_id,
            )
        finally:
            if close_client:
                await client.aclose()

    async def reply_to_comment(
        self, comment_id: str, message: str, access_token: str
    ) -> str | None:
        headers = {"Authorization": f"Bearer {access_token}"}
        close_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=15.0)
        try:
            resp = await client.post(
                X_TWEETS_URL,
                headers=headers,
                json={"text": message[:280], "reply": {"in_reply_to_tweet_id": comment_id}},
            )
            if resp.status_code >= 400:
                return None
            return str(resp.json().get("data", {}).get("id") or "") or None
        finally:
            if close_client:
                await client.aclose()

    async def fetch_post_metrics(
        self, post_id: str, access_token: str
    ) -> dict[str, int] | None:
        headers = {"Authorization": f"Bearer {access_token}"}
        close_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=20.0)
        try:
            resp = await client.get(
                f"{X_TWEETS_URL}/{post_id}",
                headers=headers,
                params={"tweet.fields": "public_metrics"},
            )
            resp.raise_for_status()
            metrics = resp.json().get("data", {}).get("public_metrics", {})
            return {
                "impressions": int(metrics.get("impression_count", 0) or 0),
                "reactions": int(metrics.get("like_count", 0) or 0),
                "comments": int(metrics.get("reply_count", 0) or 0),
                "shares": int(metrics.get("retweet_count", 0) or 0)
                + int(metrics.get("quote_count", 0) or 0),
            }
        finally:
            if close_client:
                await client.aclose()
