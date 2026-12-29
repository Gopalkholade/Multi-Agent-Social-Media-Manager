"""Tests for idempotent publishing, Meta Graph API adapter, outlier analytics, and FastAPI routes."""
from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from src.api.main import app
from src.core.security import encrypt_secret
from src.db.models import Campaign, PublishedPost, TenantOAuthToken
from src.db.session import get_db
from src.publishers.base import PublishResult, claim_idempotency_slot
from src.publishers.facebook import FacebookPublisher
from src.workers.tasks import (
    PUBLISHERS,
    evaluate_outlier_winner,
    publish_campaign_for_session,
)


@pytest.mark.asyncio
async def test_idempotency_slot_prevents_double_publish(db_session, sample_tenant):
    camp = Campaign(
        tenant_id=sample_tenant.tenant_id,
        raw_seed="Test seed",
        selected_targets=[{"platform": "facebook", "format_type": "page_post"}],
    )
    db_session.add(camp)
    await db_session.commit()

    key1, id1 = await claim_idempotency_slot(
        db_session,
        tenant_id=sample_tenant.tenant_id,
        campaign_id=camp.campaign_id,
        platform="facebook",
        format_type="page_post",
        published_copy="Hello world",
    )
    assert id1 is not None

    key2, id2 = await claim_idempotency_slot(
        db_session,
        tenant_id=sample_tenant.tenant_id,
        campaign_id=camp.campaign_id,
        platform="facebook",
        format_type="page_post",
        published_copy="Hello world",
    )
    assert key1 == key2
    assert id2 is None


@pytest.mark.asyncio
async def test_facebook_feed_and_first_comment_flow():
    recorded_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded_calls.append((request.method, str(request.url)))
        if request.url.path.endswith("/feed"):
            return httpx.Response(200, json={"id": "page123_post999"})
        if request.url.path.endswith("/comments"):
            return httpx.Response(200, json={"id": "comment_777"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fb = FacebookPublisher(http_client=client)
        res = await fb.publish(
            account_id="page123",
            access_token="tok",
            draft={
                "format_type": "page_post",
                "body_copy": "Storytelling without URLs",
                "first_comment": "Full benchmark: https://example.com",
            },
            idempotency_key="abc123",
        )
    assert res.external_post_id == "page123_post999"
    assert res.first_comment_id == "comment_777"
    assert len(recorded_calls) == 2


@pytest.mark.asyncio
async def test_facebook_reel_3_phase_upload(tmp_path):
    video_file = tmp_path / "reel.mp4"
    video_file.write_bytes(b"fake-mp4-binary")
    phases = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "upload.facebook.com" in url:
            phases.append("binary")
            return httpx.Response(200, json={"success": True})
        if request.url.path.endswith("/video_reels"):
            body = request.content.decode("utf-8")
            if "upload_phase=start" in body:
                phases.append("start")
                return httpx.Response(
                    200,
                    json={"video_id": "vid_101", "upload_url": "https://upload.facebook.com/rupload/vid_101"},
                )
            phases.append("finish")
            return httpx.Response(200, json={"success": True})
        if request.url.path.endswith("/vid_101"):
            phases.append("status_ready")
            return httpx.Response(200, json={"status": {"video_status": "ready"}})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fb = FacebookPublisher(http_client=client)
        res = await fb.publish_reel(
            page_id="page123",
            access_token="tok",
            description="Reel caption",
            video_path=str(video_file),
            first_comment=None,
            idempotency_key="reel_key",
            poll_interval_seconds=0.0,
        )
    assert res.external_post_id == "vid_101"
    assert phases == ["start", "binary", "finish", "status_ready"]


@pytest.mark.asyncio
async def test_analytics_outlier_winner_detection(db_session, sample_tenant):
    camp = Campaign(
        tenant_id=sample_tenant.tenant_id,
        raw_seed="Analytics test",
        selected_targets=[],
    )
    db_session.add(camp)
    await db_session.commit()

    # Create 3 historical baseline posts with 2% engagement rate
    for idx in range(3):
        db_session.add(
            PublishedPost(
                tenant_id=sample_tenant.tenant_id,
                campaign_id=camp.campaign_id,
                platform="facebook",
                format_type="page_post",
                idempotency_key=f"hist-{idx}",
                published_copy="Baseline",
                metrics_24h={"impressions": 1000, "reactions": 15, "comments": 3, "shares": 2},
                published_at=datetime.now(UTC) - timedelta(days=5),
            )
        )
    new_post = PublishedPost(
        tenant_id=sample_tenant.tenant_id,
        campaign_id=camp.campaign_id,
        platform="facebook",
        format_type="page_post",
        idempotency_key="winner-post",
        published_copy="Outlier winner",
    )
    db_session.add(new_post)
    await db_session.commit()

    # 5% rate > 1.5 * 2% (3%) -> should mark is_outlier_winner = True
    is_winner = await evaluate_outlier_winner(
        db_session,
        new_post,
        {"impressions": 1000, "reactions": 35, "comments": 10, "shares": 5},
        window="24h",
    )
    assert is_winner is True
    assert new_post.is_outlier_winner is True


WEBHOOK_TEST_SECRET = "test-webhook-secret"


def _sign_webhook(body: bytes, secret: str = WEBHOOK_TEST_SECRET) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


@pytest.mark.asyncio
async def test_fastapi_tenant_and_campaign_endpoints(db_session, monkeypatch):
    from src.core.config import get_settings

    monkeypatch.setattr(get_settings(), "comment_webhook_secret", WEBHOOK_TEST_SECRET)

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            health_resp = await client.get("/health")
            assert health_resp.status_code == 200

            t_resp = await client.post(
                "/tenants",
                json={
                    "name": "Tenant 1",
                    "service_tier": "LEAN",
                    "workspace_mode": "DRY_RUN",
                    "domain_profile": {"archetype": "solo_creator", "vertical": "tech"},
                    "style_dna": {"few_shot_samples": [], "forbidden_phrases": []},
                    "compliance_profile": {"jurisdiction": "IN", "regulated_vertical": "tech", "verified_credentials": {"is_verified": False}},
                },
            )
            assert t_resp.status_code == 201
            tenant_id = t_resp.json()["tenant_id"]

            byok_resp = await client.put(
                f"/tenants/{tenant_id}/byok",
                json={"keys": {"tavily": "tvly-secret"}},
            )
            assert byok_resp.status_code == 200
            assert byok_resp.json()["configured_byok_providers"] == ["tavily"]

            c_resp = await client.post(
                "/campaigns",
                json={
                    "tenant_id": tenant_id,
                    "raw_seed": "Test seed",
                    "quality_boost": True,
                    "selected_targets": [{"platform": "linkedin", "format_type": "post"}],
                },
            )
            assert c_resp.status_code == 201
            camp_id = c_resp.json()["campaign_id"]
            assert c_resp.json()["quality_boost"] is True

            hitl_resp = await client.post(
                f"/campaigns/{camp_id}/hitl",
                json={"action": "reject"},
            )
            assert hitl_resp.status_code == 200
            assert hitl_resp.json()["status"] == "FAILED"
            assert "Campaign rejected." in (hitl_resp.json()["confirmation_message"] or "")

            comment_body = json.dumps(
                {"comment_id": "c1", "text": "scam link http://bad.biz"}
            ).encode()
            comment_resp = await client.post(
                f"/webhooks/comments/{tenant_id}/facebook",
                content=comment_body,
                headers={
                    "Content-Type": "application/json",
                    "X-Webhook-Signature": _sign_webhook(comment_body),
                },
            )
            assert comment_resp.status_code == 200
            assert comment_resp.json()["classification"]["category"] == "SPAM_TOXIC"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_campaign_list_and_tenant_analytics_endpoints(db_session, sample_tenant):
    camp_a = Campaign(
        tenant_id=sample_tenant.tenant_id, raw_seed="First", status="APPROVED"
    )
    camp_b = Campaign(
        tenant_id=sample_tenant.tenant_id, raw_seed="Second", status="PUBLISHED"
    )
    db_session.add_all([camp_a, camp_b])
    await db_session.commit()

    post = PublishedPost(
        tenant_id=sample_tenant.tenant_id,
        campaign_id=camp_b.campaign_id,
        platform="linkedin",
        format_type="post",
        idempotency_key="analytics-post-1",
        published_copy="Hello",
        metrics_24h={"impressions": 1000, "reactions": 40},
        is_outlier_winner=True,
    )
    db_session.add(post)
    await db_session.commit()

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            list_resp = await client.get(f"/tenants/{sample_tenant.tenant_id}/campaigns")
            assert list_resp.status_code == 200
            assert len(list_resp.json()["campaigns"]) == 2

            filtered = await client.get(
                f"/tenants/{sample_tenant.tenant_id}/campaigns",
                params={"status_filter": "PUBLISHED"},
            )
            assert [c["raw_seed"] for c in filtered.json()["campaigns"]] == ["Second"]

            analytics = await client.get(f"/tenants/{sample_tenant.tenant_id}/analytics")
            assert analytics.status_code == 200
            body = analytics.json()
            assert body["published_posts"][0]["metrics_24h"]["impressions"] == 1000
            assert body["outlier_winner_ids"] == [str(post.post_id)]

            missing = await client.get(
                "/tenants/00000000-0000-0000-0000-000000000000/campaigns"
            )
            assert missing.status_code == 404
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_telegram_hitl_callback_resumes_paused_graph(db_session, sample_tenant, monkeypatch):
    from src.api import telegram_bot
    from src.db.models import Campaign

    camp = Campaign(
        tenant_id=sample_tenant.tenant_id,
        raw_seed="Telegram HITL",
        status="AWAITING_HITL",
    )
    db_session.add(camp)
    await db_session.commit()

    class _Factory:
        def __call__(self):
            return self

        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *exc):
            return False

    class _Msg:
        def __init__(self, chat_id: int) -> None:
            self.chat = type("_Chat", (), {"id": chat_id})()
            self.sent_messages: list[str] = []
            self.edited_markups: list[Any] = []

        async def answer(self, text: str) -> None:
            self.sent_messages.append(text)

        async def edit_reply_markup(self, reply_markup: Any = None) -> None:
            self.edited_markups.append(reply_markup)

    class _Callback:
        def __init__(self, data, chat_id=12345, user_id=1001):
            self.data = data
            self.answers = []
            self.message = _Msg(chat_id)
            self.from_user = type("_User", (), {"id": user_id})()

        async def answer(self, text=None):
            self.answers.append(text)

    resumed_calls = []

    async def fake_resume(session, campaign, tenant, decision):
        resumed_calls.append(decision)
        if decision == "reject":
            campaign.status = "FAILED"
        return campaign

    monkeypatch.setattr(telegram_bot, "get_session_factory", lambda: _Factory())
    monkeypatch.setattr(telegram_bot, "resume_campaign_for_session", fake_resume)

    # No bound chat yet: the callback must be refused.
    stranger = _Callback(f"hitl:approve:{camp.campaign_id}", chat_id=999)
    await telegram_bot.handle_hitl_callback(stranger)
    assert resumed_calls == []
    assert stranger.answers == ["You are not authorized to approve this campaign."]

    sample_tenant.telegram_chat_id = "12345"
    await db_session.commit()

    # Wrong chat: still refused.
    wrong_chat = _Callback(f"hitl:approve:{camp.campaign_id}", chat_id=999)
    await telegram_bot.handle_hitl_callback(wrong_chat)
    assert resumed_calls == []

    # Empty allow-list in the bound chat must fail closed (Security Review Finding #2).
    sample_tenant.telegram_allowed_user_ids = []
    await db_session.commit()
    empty_allowlist = _Callback(f"hitl:approve:{camp.campaign_id}", chat_id=12345, user_id=1001)
    await telegram_bot.handle_hitl_callback(empty_allowlist)
    assert resumed_calls == []
    assert empty_allowlist.answers == ["You are not authorized to approve this campaign."]

    # With an allow-list, only listed users may press the button.
    sample_tenant.telegram_allowed_user_ids = ["1001"]
    await db_session.commit()
    not_listed = _Callback(f"hitl:approve:{camp.campaign_id}", user_id=2002)
    await telegram_bot.handle_hitl_callback(not_listed)
    assert resumed_calls == []

    approve = _Callback(f"hitl:approve:{camp.campaign_id}")
    await telegram_bot.handle_hitl_callback(approve)
    assert resumed_calls == ["approve"]
    assert camp.status == "APPROVED"
    assert approve.message.edited_markups == [None]
    assert len(approve.message.sent_messages) == 1
    assert "approved" in approve.message.sent_messages[0].lower()

    # Repeated click on already-approved campaign does not re-run resume
    repeat = _Callback(f"hitl:approve:{camp.campaign_id}")
    await telegram_bot.handle_hitl_callback(repeat)
    assert resumed_calls == ["approve"]
    assert repeat.answers == ["Campaign already APPROVED."]

    camp.status = "AWAITING_HITL"
    await db_session.commit()
    reject = _Callback(f"hitl:reject:{camp.campaign_id}")
    await telegram_bot.handle_hitl_callback(reject)
    assert resumed_calls == ["approve", "reject"]
    assert camp.status == "FAILED"
    assert reject.message.edited_markups == [None]
    assert len(reject.message.sent_messages) == 1
    assert "rejected" in reject.message.sent_messages[0].lower()


@pytest.mark.asyncio
async def test_telegram_reply_and_trend_callbacks_enforce_strict_allowlist(
    db_session, sample_tenant, monkeypatch
):
    from src.api import telegram_bot
    from src.core.security import encrypt_secret
    from src.db.models import CommentReply, TenantOAuthToken

    sample_tenant.telegram_chat_id = "12345"
    sample_tenant.telegram_allowed_user_ids = []
    sample_tenant.domain_profile = {
        **sample_tenant.domain_profile,
        "trend_suggestions": [{"title": "pgvector tuning", "suggested_seed": "HNSW tuning notes"}],
    }
    tok = TenantOAuthToken(
        tenant_id=sample_tenant.tenant_id,
        platform="facebook",
        platform_account_id="fb_page_1",
        encrypted_access_token=encrypt_secret("fb-live-token"),
        status="ACTIVE",
    )
    reply = CommentReply(
        tenant_id=sample_tenant.tenant_id,
        platform="facebook",
        comment_id="c_901",
        comment_text="How does this scale?",
        suggested_reply="It scales horizontally.",
        status="QUEUED",
    )
    db_session.add_all([tok, reply])
    await db_session.commit()
    await db_session.refresh(reply)

    class _Factory:
        def __call__(self):
            return self

        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *exc):
            return False

    class _Msg:
        def __init__(self, chat_id: int) -> None:
            self.chat = type("_Chat", (), {"id": chat_id})()
            self.sent_messages: list[str] = []

        async def answer(self, text: str) -> None:
            self.sent_messages.append(text)

    class _Cb:
        def __init__(self, data: str, chat_id: int = 12345, user_id: int = 1001) -> None:
            self.data = data
            self.message = _Msg(chat_id)
            self.from_user = type("_User", (), {"id": user_id})()
            self.answers: list[str | None] = []

        async def answer(self, text: str | None = None) -> None:
            self.answers.append(text)

    class _OkFb:
        async def reply_to_comment(self, comment_id: str, text: str, access_token: str) -> str:
            return "ext_reply_1"

    enqueued: list[tuple[str, tuple[Any, ...]]] = []

    async def fake_enqueue(job_name: str, *args: Any) -> bool:
        enqueued.append((job_name, args))
        return True

    monkeypatch.setattr(telegram_bot, "get_session_factory", lambda: _Factory())
    monkeypatch.setitem(telegram_bot.PUBLISHERS, "facebook", _OkFb())
    monkeypatch.setattr(telegram_bot, "enqueue_arq_job", fake_enqueue)

    # 1. Empty allowlist must reject both reply_approve and trend_draft (fail closed).
    r_empty = _Cb(f"reply_approve:{reply.reply_id}")
    t_empty = _Cb(f"trend_draft:{sample_tenant.tenant_id}:0")
    await telegram_bot.handle_reply_approve_callback(r_empty)
    await telegram_bot.handle_trend_draft_callback(t_empty)
    assert r_empty.answers == ["Unauthorized."]
    assert t_empty.answers == ["Unauthorized."]

    # 2. Populated allowlist rejects unauthorized user ID and wrong chat ID.
    sample_tenant.telegram_allowed_user_ids = ["1001"]
    await db_session.commit()

    r_bad_user = _Cb(f"reply_approve:{reply.reply_id}", chat_id=12345, user_id=2002)
    t_bad_user = _Cb(f"trend_draft:{sample_tenant.tenant_id}:0", chat_id=12345, user_id=2002)
    r_bad_chat = _Cb(f"reply_approve:{reply.reply_id}", chat_id=99999, user_id=1001)
    t_bad_chat = _Cb(f"trend_draft:{sample_tenant.tenant_id}:0", chat_id=99999, user_id=1001)
    await telegram_bot.handle_reply_approve_callback(r_bad_user)
    await telegram_bot.handle_trend_draft_callback(t_bad_user)
    await telegram_bot.handle_reply_approve_callback(r_bad_chat)
    await telegram_bot.handle_trend_draft_callback(t_bad_chat)
    assert r_bad_user.answers == ["Unauthorized."]
    assert t_bad_user.answers == ["Unauthorized."]
    assert r_bad_chat.answers == ["Unauthorized."]
    assert t_bad_chat.answers == ["Unauthorized."]
    assert enqueued == []

    # 3. Listed user in bound chat succeeds.
    r_ok = _Cb(f"reply_approve:{reply.reply_id}", chat_id=12345, user_id=1001)
    t_ok = _Cb(f"trend_draft:{sample_tenant.tenant_id}:0", chat_id=12345, user_id=1001)
    await telegram_bot.handle_reply_approve_callback(r_ok)
    await telegram_bot.handle_trend_draft_callback(t_ok)
    assert r_ok.answers == ["Reply sent!"]
    assert reply.status == "SENT"
    assert t_ok.answers == ["Trend campaign queued!"]
    assert len(enqueued) == 1


class _FailingPublisher:
    platform_name = "x"

    async def publish(self, *, account_id, access_token, draft, idempotency_key, dry_run=False):
        raise RuntimeError("upstream 500")


class _OkPublisher:
    platform_name = "x"

    async def publish(self, *, account_id, access_token, draft, idempotency_key, dry_run=False):
        return PublishResult(
            platform="x",
            format_type="single_post",
            idempotency_key=idempotency_key,
            external_post_id="x_123",
        )


@pytest.mark.asyncio
async def test_publish_failure_releases_slot_and_marks_failed(db_session, sample_tenant, monkeypatch):
    camp = Campaign(
        tenant_id=sample_tenant.tenant_id,
        raw_seed="Publish failure",
        status="APPROVED",
        drafts={
            "x:single_post": {
                "platform": "x",
                "format_type": "single_post",
                "body_copy": "hello",
            }
        },
    )
    db_session.add(camp)
    db_session.add(
        TenantOAuthToken(
            tenant_id=sample_tenant.tenant_id,
            platform="x",
            platform_account_id="acct_1",
            encrypted_access_token=encrypt_secret("token_abc"),
            status="ACTIVE",
        )
    )
    await db_session.commit()
    monkeypatch.setitem(PUBLISHERS, "x", _FailingPublisher())

    results = await publish_campaign_for_session(db_session, camp, sample_tenant)

    assert camp.status == "FAILED"
    assert results[0]["error"].startswith("publish_failed")
    # The claimed idempotency slot is released so the draft can be retried.
    leftover = await db_session.execute(
        select(PublishedPost).where(PublishedPost.campaign_id == camp.campaign_id)
    )
    assert leftover.scalars().all() == []

    monkeypatch.setitem(PUBLISHERS, "x", _OkPublisher())
    retry_results = await publish_campaign_for_session(db_session, camp, sample_tenant)
    assert camp.status == "PUBLISHED"
    assert retry_results[0]["external_post_id"] == "x_123"


@pytest.mark.asyncio
async def test_publish_without_oauth_token_fails_instead_of_dry_run(db_session, sample_tenant, monkeypatch):
    camp = Campaign(
        tenant_id=sample_tenant.tenant_id,
        raw_seed="Missing token",
        status="APPROVED",
        drafts={
            "x:single_post": {"platform": "x", "format_type": "single_post", "body_copy": "hi"}
        },
    )
    db_session.add(camp)
    await db_session.commit()
    monkeypatch.setitem(PUBLISHERS, "x", _OkPublisher())

    results = await publish_campaign_for_session(db_session, camp, sample_tenant)

    assert camp.status == "FAILED"
    assert results[0]["error"] == "missing_oauth_token"


@pytest.mark.asyncio
async def test_dry_run_publish_leaves_campaign_approved(db_session, sample_tenant, monkeypatch):
    sample_tenant.workspace_mode = "DRY_RUN"
    camp = Campaign(
        tenant_id=sample_tenant.tenant_id,
        raw_seed="Dry run",
        status="APPROVED",
        drafts={
            "x:single_post": {"platform": "x", "format_type": "single_post", "body_copy": "hi"}
        },
    )
    db_session.add(camp)
    await db_session.commit()

    results = await publish_campaign_for_session(db_session, camp, sample_tenant)

    assert camp.status == "APPROVED"
    assert results[0]["dry_run"] is True


@pytest.mark.asyncio
async def test_require_api_key_dependency_directly(monkeypatch):
    from fastapi import HTTPException

    from src.api.auth import require_api_key
    from src.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "api_key", "")
    monkeypatch.setattr(settings, "api_host", "0.0.0.0")
    with pytest.raises(HTTPException) as unconfigured:
        await require_api_key(None)
    assert unconfigured.value.status_code == 503

    monkeypatch.setattr(settings, "api_host", "127.0.0.1")
    assert await require_api_key(None) is None

    monkeypatch.setattr(settings, "api_key", "secret-key")
    assert await require_api_key("secret-key") is None
    with pytest.raises(HTTPException) as missing:
        await require_api_key(None)
    assert missing.value.status_code == 401
    with pytest.raises(HTTPException) as wrong:
        await require_api_key("nope")
    assert wrong.value.status_code == 401


@pytest.mark.asyncio
async def test_api_key_enforced_when_configured(monkeypatch):
    from src.api.main import app
    from src.core.config import get_settings

    monkeypatch.setattr(get_settings(), "api_key", "secret-key")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        assert (await client.get("/health")).status_code == 200
        missing = await client.get("/tenants/00000000-0000-0000-0000-000000000000")
        assert missing.status_code == 401
        wrong = await client.get(
            "/tenants/00000000-0000-0000-0000-000000000000",
            headers={"X-API-Key": "nope"},
        )
        assert wrong.status_code == 401
        ok = await client.post(
            "/campaigns",
            json={},
            headers={"X-API-Key": "secret-key"},
        )
        assert ok.status_code != 401


@pytest.mark.asyncio
async def test_comment_webhook_requires_valid_signature(monkeypatch):
    from src.api.main import app
    from src.core.config import get_settings

    settings = get_settings()
    url = "/webhooks/comments/00000000-0000-0000-0000-000000000000/facebook"
    body = json.dumps({"comment_id": "c1", "text": "hello"}).encode()
    headers = {"Content-Type": "application/json"}

    monkeypatch.setattr(settings, "comment_webhook_secret", "")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        unconfigured = await client.post(url, content=body, headers=headers)
        assert unconfigured.status_code == 503

    monkeypatch.setattr(settings, "comment_webhook_secret", WEBHOOK_TEST_SECRET)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        missing = await client.post(url, content=body, headers=headers)
        assert missing.status_code == 401
        wrong = await client.post(
            url,
            content=body,
            headers={**headers, "X-Webhook-Signature": _sign_webhook(body, "wrong")},
        )
        assert wrong.status_code == 401
        tampered = await client.post(
            url,
            content=body + b" ",
            headers={**headers, "X-Webhook-Signature": _sign_webhook(body)},
        )
        assert tampered.status_code == 401


@pytest.mark.asyncio
async def test_telegram_webhook_requires_configured_secret(monkeypatch):
    from src.api.main import app
    from src.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "telegram_webhook_secret", "")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        unconfigured = await client.post("/webhooks/telegram", json={})
        assert unconfigured.status_code == 503

    monkeypatch.setattr(settings, "telegram_webhook_secret", "tg-secret")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        wrong = await client.post(
            "/webhooks/telegram",
            json={},
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
        )
        assert wrong.status_code == 403
        missing = await client.post("/webhooks/telegram", json={})
        assert missing.status_code == 403


QUESTION_CLASSIFICATION = {
    "category": "QUESTION",
    "action": "HITL_REPLY_QUEUE",
    "suggested_reply": "Yes, it supports PostgreSQL 16.",
}


def _override_db(session):
    async def override_get_db():
        yield session

    return override_get_db


@pytest.mark.asyncio
async def test_question_comment_queues_reply_and_lists_it(db_session, sample_tenant, monkeypatch):
    from src.api import routes_campaigns
    from src.core.config import get_settings

    monkeypatch.setattr(get_settings(), "comment_webhook_secret", WEBHOOK_TEST_SECRET)

    async def fake_classify(text, providers):
        return dict(QUESTION_CLASSIFICATION)

    monkeypatch.setattr(routes_campaigns, "classify_incoming_comment", fake_classify)

    app.dependency_overrides[get_db] = _override_db(db_session)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            body = json.dumps(
                {"comment_id": "c-q1", "text": "Does this support PostgreSQL 16?"}
            ).encode()
            resp = await client.post(
                f"/webhooks/comments/{sample_tenant.tenant_id}/facebook",
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Webhook-Signature": _sign_webhook(body),
                },
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["classification"]["action"] == "HITL_REPLY_QUEUE"
            assert data["queued_reply_id"] is not None

            listed = await client.get(f"/tenants/{sample_tenant.tenant_id}/reply-queue")
            assert listed.status_code == 200
            items = listed.json()
            assert len(items) == 1
            item = items[0]
            assert item["reply_id"] == data["queued_reply_id"]
            assert item["comment_id"] == "c-q1"
            assert item["status"] == "QUEUED"
            assert item["suggested_reply"] == QUESTION_CLASSIFICATION["suggested_reply"]
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_reply_queue_excludes_other_tenants(db_session, sample_tenant):
    from src.db.models import CommentReply, Tenant

    other = Tenant(
        tenant_id=__import__("uuid").uuid4(),
        name="Other",
        service_tier="LEAN",
        workspace_mode="DRY_RUN",
        domain_profile={},
        style_dna={},
        compliance_profile={},
    )
    db_session.add(other)
    await db_session.commit()

    db_session.add_all(
        [
            CommentReply(
                tenant_id=sample_tenant.tenant_id,
                platform="facebook",
                comment_id="mine",
                comment_text="q",
                suggested_reply="a",
            ),
            CommentReply(
                tenant_id=other.tenant_id,
                platform="facebook",
                comment_id="theirs",
                comment_text="q",
                suggested_reply="a",
            ),
        ]
    )
    await db_session.commit()

    app.dependency_overrides[get_db] = _override_db(db_session)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get(f"/tenants/{sample_tenant.tenant_id}/reply-queue")
            assert resp.status_code == 200
            assert [r["comment_id"] for r in resp.json()] == ["mine"]
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_approve_queued_reply_sends_via_facebook(db_session, sample_tenant, monkeypatch):
    from src.db.models import CommentReply, TenantOAuthToken

    token = TenantOAuthToken(
        tenant_id=sample_tenant.tenant_id,
        platform="facebook",
        platform_account_id="page-1",
        encrypted_access_token=encrypt_secret("page-access-token"),
        status="ACTIVE",
    )
    reply = CommentReply(
        tenant_id=sample_tenant.tenant_id,
        platform="facebook",
        comment_id="c-approve",
        comment_text="Is it out?",
        suggested_reply="Yes, it ships today.",
    )
    db_session.add_all([token, reply])
    await db_session.commit()
    await db_session.refresh(reply)

    calls = []

    async def fake_reply(self, comment_id, message, access_token):
        calls.append((comment_id, message, access_token))
        return "reply-ext-1"

    monkeypatch.setattr(FacebookPublisher, "reply_to_comment", fake_reply)

    app.dependency_overrides[get_db] = _override_db(db_session)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.post(
                f"/replies/{reply.reply_id}/approve", json={}
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "SENT"
            assert body["external_reply_id"] == "reply-ext-1"
            assert calls == [("c-approve", "Yes, it ships today.", "page-access-token")]

            again = await client.post(
                f"/replies/{reply.reply_id}/approve", json={}
            )
            assert again.status_code == 409
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_approve_reply_failure_marks_failed(db_session, sample_tenant, monkeypatch):
    from src.db.models import CommentReply, TenantOAuthToken

    db_session.add_all(
        [
            TenantOAuthToken(
                tenant_id=sample_tenant.tenant_id,
                platform="facebook",
                platform_account_id="page-2",
                encrypted_access_token=encrypt_secret("page-access-token"),
                status="ACTIVE",
            ),
            CommentReply(
                tenant_id=sample_tenant.tenant_id,
                platform="facebook",
                comment_id="c-fail",
                comment_text="q",
                suggested_reply="a",
            ),
        ]
    )
    await db_session.commit()
    reply = await db_session.scalar(
        select(CommentReply).where(CommentReply.comment_id == "c-fail")
    )

    async def fake_reply(self, comment_id, message, access_token):
        return None

    monkeypatch.setattr(FacebookPublisher, "reply_to_comment", fake_reply)

    app.dependency_overrides[get_db] = _override_db(db_session)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.post(f"/replies/{reply.reply_id}/approve", json={})
            assert resp.status_code == 502
    finally:
        app.dependency_overrides.clear()

    await db_session.refresh(reply)
    assert reply.status == "FAILED"


@pytest.mark.asyncio
async def test_create_campaign_with_scheduled_at_is_scheduled(
    db_session, sample_tenant, monkeypatch
):
    app.dependency_overrides[get_db] = _override_db(db_session)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            scheduled_time = datetime.now(UTC) + timedelta(hours=3)
            resp = await client.post(
                "/campaigns",
                json={
                    "tenant_id": str(sample_tenant.tenant_id),
                    "raw_seed": "Later campaign",
                    "selected_targets": [{"platform": "linkedin", "format_type": "post"}],
                    "scheduled_at": scheduled_time.isoformat(),
                },
            )
            assert resp.status_code == 201
            data = resp.json()
            assert data["status"] == "SCHEDULED"
            assert data["scheduled_at"] is not None

        now = datetime.now(UTC)
        due = Campaign(
            tenant_id=sample_tenant.tenant_id,
            raw_seed="Due now",
            status="SCHEDULED",
            scheduled_at=now - timedelta(minutes=1),
        )
        future = Campaign(
            tenant_id=sample_tenant.tenant_id,
            raw_seed="Later",
            status="SCHEDULED",
            scheduled_at=now + timedelta(hours=1),
        )
        db_session.add_all([due, future])
        await db_session.commit()
        await db_session.refresh(due)
        await db_session.refresh(future)

        from src.workers import tasks

        enqueued = []

        class FakePool:
            async def enqueue_job(self, name, *args):
                enqueued.append((name, args))

            async def aclose(self):
                return None

        async def fake_create_pool(*args, **kwargs):
            return FakePool()

        class FakeSessionCtx:
            async def __aenter__(self):
                return db_session

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(tasks, "get_session_factory", lambda: FakeSessionCtx)
        monkeypatch.setattr(tasks, "create_pool", fake_create_pool)
        result = await tasks.check_scheduled_campaigns({})

        assert result == {"enqueued": 1}
        assert enqueued == [("run_campaign_task", (str(due.campaign_id),))]
        await db_session.refresh(due)
        await db_session.refresh(future)
        assert due.status == "RUNNING"
        assert future.status == "SCHEDULED"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_publish_persists_content_embedding(db_session, sample_tenant, monkeypatch):
    sample_tenant.workspace_mode = "DRY_RUN"
    camp = Campaign(
        tenant_id=sample_tenant.tenant_id,
        raw_seed="Pgvector deduplication",
        status="APPROVED",
        drafts={
            "x:single_post": {
                "platform": "x",
                "format_type": "single_post",
                "body_copy": "Pgvector HNSW cuts RAG infrastructure complexity.",
            }
        },
    )
    db_session.add(camp)
    await db_session.commit()

    await publish_campaign_for_session(db_session, camp, sample_tenant)

    post = await db_session.scalar(
        select(PublishedPost).where(PublishedPost.campaign_id == camp.campaign_id)
    )
    assert post is not None
    assert isinstance(post.content_embedding, list)
    assert len(post.content_embedding) == 1536
    assert any(v != 0.0 for v in post.content_embedding)


@pytest.mark.asyncio
async def test_open_campaign_graph_keeps_postgres_checkpointer_open(
    db_session, monkeypatch
):
    import sys
    import types

    from langgraph.checkpoint.memory import MemorySaver

    from src.core.config import get_settings
    from src.workers import tasks
    from tests.conftest import make_fake_providers

    events: list[str] = []

    class FakeSaverCM:
        def __init__(self, conn_str: str) -> None:
            self.conn_str = conn_str

        async def __aenter__(self):
            events.append("enter")
            self.saver = MemorySaver()
            self.saver.setup = self._setup  # type: ignore[attr-defined]
            return self.saver

        async def _setup(self) -> None:
            events.append("setup")

        async def __aexit__(self, exc_type, exc, tb):
            events.append("exit")
            return False

    fake_aio = types.ModuleType("langgraph.checkpoint.postgres.aio")
    fake_aio.AsyncPostgresSaver = type(  # type: ignore[attr-defined]
        "AsyncPostgresSaver",
        (),
        {"from_conn_string": staticmethod(lambda uri: FakeSaverCM(uri))},
    )
    monkeypatch.setitem(sys.modules, "langgraph.checkpoint.postgres.aio", fake_aio)
    monkeypatch.setattr(get_settings(), "langgraph_pg_uri", "postgresql://fake/db")

    providers = make_fake_providers()
    async with tasks._open_campaign_graph(providers, db_session) as graph:
        events.append("inside_with")
        assert graph is not None
        assert events == ["enter", "setup", "inside_with"]

    assert events == ["enter", "setup", "inside_with", "exit"]


@pytest.mark.asyncio
async def test_preflight_autopilot_fails_fast_without_oauth(db_session, sample_tenant):
    from src.workers.tasks import execute_campaign_for_session

    sample_tenant.workspace_mode = "AUTO_PILOT"
    camp = Campaign(
        tenant_id=sample_tenant.tenant_id,
        raw_seed="Pre-flight check",
        selected_targets=[{"platform": "linkedin", "format_type": "post"}],
        status="RUNNING",
    )
    db_session.add(camp)
    await db_session.commit()

    result = await execute_campaign_for_session(db_session, camp, sample_tenant)

    assert result.status == "FAILED"
    assert float(result.usd_spent) == 0.0
    assert result.gate_reports["preflight"]["passed"] is False
    assert result.gate_reports["preflight"]["missing_oauth_platforms"] == ["linkedin"]


@pytest.mark.asyncio
async def test_analytics_sync_filters_due_window_only(db_session, sample_tenant, monkeypatch):
    from src.workers import tasks

    camp = Campaign(
        tenant_id=sample_tenant.tenant_id,
        raw_seed="Window filter",
        selected_targets=[],
    )
    db_session.add(camp)
    db_session.add(
        TenantOAuthToken(
            tenant_id=sample_tenant.tenant_id,
            platform="facebook",
            platform_account_id="page-1",
            encrypted_access_token=encrypt_secret("fb-tok"),
            status="ACTIVE",
        )
    )
    await db_session.commit()

    now = datetime.now(UTC)
    too_fresh = PublishedPost(
        tenant_id=sample_tenant.tenant_id,
        campaign_id=camp.campaign_id,
        platform="facebook",
        format_type="page_post",
        idempotency_key="fresh-1h",
        external_post_id="fb_fresh",
        published_copy="Fresh",
        published_at=now - timedelta(hours=1),
    )
    already_synced = PublishedPost(
        tenant_id=sample_tenant.tenant_id,
        campaign_id=camp.campaign_id,
        platform="facebook",
        format_type="page_post",
        idempotency_key="synced-30h",
        external_post_id="fb_synced",
        published_copy="Synced",
        metrics_24h={"impressions": 100, "reactions": 5, "comments": 0, "shares": 0},
        published_at=now - timedelta(hours=30),
    )
    due_24h = PublishedPost(
        tenant_id=sample_tenant.tenant_id,
        campaign_id=camp.campaign_id,
        platform="facebook",
        format_type="page_post",
        idempotency_key="due-25h",
        external_post_id="fb_due",
        published_copy="Due",
        published_at=now - timedelta(hours=25),
    )
    db_session.add_all([too_fresh, already_synced, due_24h])
    await db_session.commit()

    fetched_ids: list[str] = []

    async def fake_fetch(self, post_id, access_token):
        fetched_ids.append(post_id)
        return {"impressions": 500, "reactions": 20, "comments": 5, "shares": 2}

    class FakeSessionCtx:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(FacebookPublisher, "fetch_post_metrics", fake_fetch)
    monkeypatch.setattr(tasks, "get_session_factory", lambda: FakeSessionCtx)

    res = await tasks.analytics_sync_task({}, window="24h")
    assert res["updated"] == 1
    assert fetched_ids == ["fb_due"]


@pytest.mark.asyncio
async def test_execute_campaign_hitl_persists_drafts_and_gate_reports(
    db_session, sample_tenant, monkeypatch
):
    import json

    from src.workers import tasks
    from tests.conftest import make_fake_providers

    fake_providers = make_fake_providers(
        {
            "researcher": [
                json.dumps(
                    {
                        "claims": [
                            {
                                "claim_id": "C1",
                                "statement": "Pgvector HNSW cuts p95 latency by 42%.",
                                "source_url": "https://example.com/bench",
                            }
                        ]
                    }
                )
            ],
            "formatter": [
                json.dumps(
                    {
                        "thesis": "Pgvector HNSW",
                        "angle_type": "teardown",
                        "hook_variants": {"linkedin": ["Hook 1", "Hook 2"]},
                        "blueprints": {"linkedin": "BP"},
                    }
                )
            ],
            "creator": [
                json.dumps(
                    {
                        "body_copy": "Pgvector HNSW cuts p95 latency by 42% on 10M vectors in production.",
                        "cited_claim_ids": ["C1"],
                    }
                )
            ],
            "auditor": [json.dumps({"passed": True, "violations": []})],
            "penalizer": [json.dumps({"low_info_gain": False})],
            "moderator": [json.dumps({"passed": True, "flagged_reasons": []})],
        }
    )
    monkeypatch.setattr(tasks, "_resolve_tenant_providers", lambda t, c: fake_providers)

    sample_tenant.workspace_mode = "HITL_APPROVAL"
    camp = Campaign(
        tenant_id=sample_tenant.tenant_id,
        raw_seed="Pgvector HNSW",
        selected_targets=[{"platform": "linkedin", "format_type": "post"}],
        status="RUNNING",
    )
    db_session.add(camp)
    await db_session.commit()
    await db_session.refresh(camp)

    updated = await tasks.execute_campaign_for_session(db_session, camp, sample_tenant)

    assert updated.status == "AWAITING_HITL"
    assert len(updated.evidence_ledger) == 1
    assert "linkedin:post" in updated.drafts
    assert updated.gate_reports["penalizer"]["passed"] is True
    assert updated.gate_reports["audit"]["passed"] is True


@pytest.mark.asyncio
async def test_async_fb_reel_publish_and_poll_task(db_session, sample_tenant, monkeypatch, tmp_path):
    from src.workers import tasks

    video_file = tmp_path / "reel.mp4"
    video_file.write_bytes(b"mp4")

    statuses = ["processing", "ready"]
    posted_comments: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "upload.facebook.com" in str(request.url):
            return httpx.Response(200, json={"success": True})
        if request.url.path.endswith("/video_reels"):
            body = request.content.decode("utf-8")
            if "upload_phase=start" in body:
                return httpx.Response(
                    200,
                    json={"video_id": "vid_async_1", "upload_url": "https://upload.facebook.com/up"},
                )
            return httpx.Response(200, json={"success": True})
        if request.url.path.endswith("/vid_async_1"):
            state = statuses.pop(0)
            return httpx.Response(200, json={"status": {"video_status": state}})
        if request.url.path.endswith("/vid_async_1/comments"):
            posted_comments.append(request.content.decode("utf-8"))
            return httpx.Response(200, json={"id": "c_async_1"})
        return httpx.Response(404)

    db_session.add(
        TenantOAuthToken(
            tenant_id=sample_tenant.tenant_id,
            platform="facebook",
            platform_account_id="page-1",
            encrypted_access_token=encrypt_secret("fb-tok"),
            status="ACTIVE",
        )
    )
    await db_session.commit()

    enqueued: list[tuple[str, tuple]] = []

    class FakePool:
        async def enqueue_job(self, name, *args, **kwargs):
            enqueued.append((name, args))

        async def aclose(self):
            return None

    async def fake_pool(*args, **kwargs):
        return FakePool()

    class FakeSessionCtx:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *exc):
            return False

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fb = FacebookPublisher(http_client=client)
        res = await fb.publish_reel(
            page_id="page-1",
            access_token="fb-tok",
            description="Async reel",
            video_path=str(video_file),
            first_comment="Link in comment",
            idempotency_key="async-reel-1",
            wait_for_ready=False,
        )
        assert res.raw_response == {"video_id": "vid_async_1", "processing_pending": True}

        monkeypatch.setitem(tasks.PUBLISHERS, "facebook", fb)
        monkeypatch.setattr(tasks, "get_session_factory", lambda: FakeSessionCtx)
        monkeypatch.setattr(tasks, "create_pool", fake_pool)

        # First poll: processing -> re-enqueues poll_fb_reel_status
        r1 = await tasks.poll_fb_reel_status(
            {}, str(sample_tenant.tenant_id), "vid_async_1", "Link in comment", 0
        )
        assert r1["ready"] is False
        assert len(enqueued) == 1 and enqueued[0][0] == "poll_fb_reel_status"

        # Second poll: ready -> posts first_comment
        r2 = await tasks.poll_fb_reel_status(
            {}, str(sample_tenant.tenant_id), "vid_async_1", "Link in comment", 1
        )
        assert r2 == {"video_id": "vid_async_1", "ready": True, "first_comment_id": "c_async_1"}
        assert len(posted_comments) == 1


@pytest.mark.asyncio
async def test_cron_token_expiry_telegram_alert_and_monthly_reset(
    db_session, sample_tenant, monkeypatch
):
    from decimal import Decimal

    from src.api import telegram_bot
    from src.workers import cron

    sample_tenant.telegram_chat_id = "5089360041"
    sample_tenant.current_month_spend_usd = Decimal("3.2500")
    db_session.add(
        TenantOAuthToken(
            tenant_id=sample_tenant.tenant_id,
            platform="linkedin",
            platform_account_id="urn:li:person:1",
            encrypted_access_token=encrypt_secret("li-tok"),
            expires_at=datetime.now(UTC) + timedelta(hours=12),
            status="ACTIVE",
        )
    )
    await db_session.commit()

    class FakeSessionCtx:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *exc):
            return False

    alerts: list[tuple[str, str, str]] = []

    async def fake_alert(chat_id, platform, account_id, expires_at):
        alerts.append((chat_id, platform, account_id))
        return True

    monkeypatch.setattr(cron, "get_session_factory", lambda: FakeSessionCtx)
    monkeypatch.setattr(telegram_bot, "send_token_expiry_alert", fake_alert)

    expiry_res = await cron.scan_expiring_tokens({})
    assert expiry_res == {"flagged_expiring_soon": 1, "telegram_alerts_sent": 1}
    assert alerts == [("5089360041", "linkedin", "urn:li:person:1")]

    reset_res = await cron.reset_monthly_tenant_spend({})
    assert reset_res["tenants_reset"] == 1
    await db_session.refresh(sample_tenant)
    assert float(sample_tenant.current_month_spend_usd) == 0.0


@pytest.mark.asyncio
async def test_facebook_multi_photo_and_linkedin_x_parity(tmp_path):
    from src.publishers.linkedin import LinkedInPublisher
    from src.publishers.x_twitter import XTwitterPublisher

    # 1. Facebook multi_photo
    fb_calls: list[str] = []

    def fb_handler(request: httpx.Request) -> httpx.Response:
        fb_calls.append(request.url.path)
        if request.url.path.endswith("/photos"):
            return httpx.Response(200, json={"id": f"photo_{len(fb_calls)}"})
        if request.url.path.endswith("/feed"):
            assert "attached_media" in request.content.decode("utf-8")
            return httpx.Response(200, json={"id": "page1_multi99"})
        if request.url.path.endswith("/comments"):
            return httpx.Response(200, json={"id": "fc_1"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fb_handler)) as client:
        fb = FacebookPublisher(http_client=client)
        fb_res = await fb.publish(
            account_id="page1",
            access_token="tok",
            draft={
                "format_type": "multi_photo",
                "body_copy": "Multi photo teardown",
                "first_comment": "Ref: https://example.com",
                "media_assets": [
                    {"public_url": "https://cdn.example.com/1.png"},
                    {"public_url": "https://cdn.example.com/2.png"},
                ],
            },
            idempotency_key="mp-1",
        )
    assert fb_res.external_post_id == "page1_multi99"
    assert fb_res.first_comment_id == "fc_1"

    # 2. LinkedIn article + image post + reply + metrics
    png = tmp_path / "arch.png"
    png.write_bytes(b"pngbytes")

    def li_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "images?action=initializeUpload" in url:
            return httpx.Response(
                200,
                json={"value": {"uploadUrl": "https://li.upload/img", "image": "urn:li:image:9"}},
            )
        if "li.upload/img" in url:
            return httpx.Response(201)
        if request.url.path.endswith("/posts"):
            return httpx.Response(201, headers={"x-restli-id": "urn:li:share:55"})
        if "/socialActions/" in request.url.path:
            return httpx.Response(201, json={"id": "li_reply_1"})
        if "/socialMetadata/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "impressionCount": 800,
                    "reactionSummaries": {"LIKE": {"count": 25}},
                    "commentSummary": {"count": 4},
                    "shareCount": 3,
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(li_handler)) as client:
        li = LinkedInPublisher(http_client=client)
        li_post = await li.publish(
            account_id="123",
            access_token="tok",
            draft={
                "format_type": "post",
                "body_copy": "Diagram post",
                "media_assets": [{"path": str(png)}],
            },
            idempotency_key="li-img-1",
        )
        assert li_post.external_post_id == "urn:li:share:55"
        assert await li.reply_to_comment("urn:li:activity:1", "Thanks!", "tok") == "li_reply_1"
        li_metrics = await li.fetch_post_metrics("urn:li:share:55", "tok")
        assert li_metrics == {"impressions": 800, "reactions": 25, "comments": 4, "shares": 3}

    # 3. X reply + metrics
    def x_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, json={"data": {"id": "tw_reply_1"}})
        return httpx.Response(
            200,
            json={
                "data": {
                    "public_metrics": {
                        "impression_count": 1200,
                        "like_count": 40,
                        "reply_count": 6,
                        "retweet_count": 5,
                        "quote_count": 2,
                    }
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(x_handler)) as client:
        xp = XTwitterPublisher(http_client=client)
        assert await xp.reply_to_comment("tw_root", "Good question!", "xtok") == "tw_reply_1"
        assert await xp.fetch_post_metrics("tw_root", "xtok") == {
            "impressions": 1200,
            "reactions": 40,
            "comments": 6,
            "shares": 7,
        }


@pytest.mark.asyncio
async def test_list_tenants_oauth_and_proof_artifacts_endpoints(db_session, sample_tenant):
    db_session.add(
        TenantOAuthToken(
            tenant_id=sample_tenant.tenant_id,
            platform="facebook",
            platform_account_id="page_99",
            encrypted_access_token=encrypt_secret("top-secret-token"),
            status="ACTIVE",
        )
    )
    await db_session.commit()

    app.dependency_overrides[get_db] = _override_db(db_session)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            tenants_resp = await client.get("/tenants")
            assert tenants_resp.status_code == 200
            assert len(tenants_resp.json()) == 1
            assert tenants_resp.json()[0]["tenant_id"] == str(sample_tenant.tenant_id)

            oauth_resp = await client.get(f"/tenants/{sample_tenant.tenant_id}/oauth")
            assert oauth_resp.status_code == 200
            assert oauth_resp.json()[0]["platform_account_id"] == "page_99"
            assert "top-secret-token" not in oauth_resp.text

            art_post = await client.post(
                f"/tenants/{sample_tenant.tenant_id}/proof-artifacts",
                json={"title": "Doc 1", "artifact_type": "document", "content_text": "Proof fact"},
            )
            assert art_post.status_code == 201

            art_list = await client.get(f"/tenants/{sample_tenant.tenant_id}/proof-artifacts")
            assert art_list.status_code == 200
            assert len(art_list.json()) == 1
            assert art_list.json()[0]["title"] == "Doc 1"

            art_del = await client.delete(
                f"/tenants/{sample_tenant.tenant_id}/proof-artifacts/{art_list.json()[0]['artifact_id']}"
            )
            assert art_del.status_code == 200
            assert art_del.json()["deleted"] is True

            art_empty = await client.get(f"/tenants/{sample_tenant.tenant_id}/proof-artifacts")
            assert art_empty.status_code == 200
            assert art_empty.json() == []
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_failure_reason_recorded_and_retry_publish(db_session, sample_tenant, monkeypatch):
    sample_tenant.workspace_mode = "HITL_APPROVAL"
    camp = Campaign(
        tenant_id=sample_tenant.tenant_id,
        raw_seed="Retryable publish failure seed",
        status="APPROVED",
        selected_targets=[{"platform": "linkedin", "format_type": "post"}],
        drafts={
            "linkedin:post": {
                "platform": "linkedin",
                "format_type": "post",
                "body_copy": "PostgreSQL + pgvector eliminates dual writes.",
                "cited_claim_ids": ["C1"],
            }
        },
        gate_reports={
            "audit": {"passed": True, "zero_proof_violations": []},
            "legal": {"passed": True},
            "penalizer": {"score": 9.2, "passed": True},
            "moderator": {"passed": True},
        },
    )
    db_session.add(camp)
    await db_session.commit()
    await db_session.refresh(camp)

    # First publish fails because no LinkedIn OAuth token exists
    await publish_campaign_for_session(db_session, camp, sample_tenant)
    await db_session.refresh(camp)
    assert camp.status == "FAILED"
    assert camp.failure_reason is not None
    assert "missing active OAuth token" in camp.failure_reason
    assert camp.gate_reports["publish"]["passed"] is False

    # Stub publisher and add LinkedIn OAuth token, then retry via API
    class _StubLinkedIn:
        async def publish(self, **kwargs):
            return PublishResult(
                platform="linkedin",
                format_type="post",
                idempotency_key=kwargs["idempotency_key"],
                external_post_id="urn:li:share:retry-ok",
                dry_run=False,
                raw_response={"id": "urn:li:share:retry-ok"},
            )

    monkeypatch.setitem(PUBLISHERS, "linkedin", _StubLinkedIn())
    db_session.add(
        TenantOAuthToken(
            tenant_id=sample_tenant.tenant_id,
            platform="linkedin",
            platform_account_id="li_org_1",
            encrypted_access_token=encrypt_secret("li-secret-token"),
            status="ACTIVE",
        )
    )
    await db_session.commit()

    app.dependency_overrides[get_db] = _override_db(db_session)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            failed_resp = await client.get(f"/campaigns/{camp.campaign_id}")
            assert failed_resp.status_code == 200
            assert "missing active OAuth token" in (failed_resp.json()["failure_reason"] or "")

            retry_resp = await client.post(
                f"/campaigns/{camp.campaign_id}/retry",
                json={"mode": "auto"},
            )
            assert retry_resp.status_code == 200
            data = retry_resp.json()
            assert data["status"] == "PUBLISHED"
            assert data["failure_reason"] is None
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_delete_and_bulk_delete_campaigns(db_session, sample_tenant):
    camps = [
        Campaign(
            tenant_id=sample_tenant.tenant_id,
            raw_seed=f"Delete seed {i}",
            status="FAILED",
            failure_reason=f"Reason {i}",
        )
        for i in range(3)
    ]
    db_session.add_all(camps)
    await db_session.commit()
    for c in camps:
        await db_session.refresh(c)

    # Attach a published post to camp[0] to verify FK child cleanup
    db_session.add(
        PublishedPost(
            tenant_id=sample_tenant.tenant_id,
            campaign_id=camps[0].campaign_id,
            platform="linkedin",
            format_type="post",
            published_copy="Published body",
            idempotency_key="del-test-idem-1",
        )
    )
    await db_session.commit()

    app.dependency_overrides[get_db] = _override_db(db_session)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            del_one = await client.delete(f"/campaigns/{camps[0].campaign_id}")
            assert del_one.status_code == 200
            assert del_one.json()["deleted_count"] == 1

            missing = await client.get(f"/campaigns/{camps[0].campaign_id}")
            assert missing.status_code == 404

            bulk = await client.post(
                "/campaigns/bulk-delete",
                json={
                    "campaign_ids": [
                        str(camps[1].campaign_id),
                        str(camps[2].campaign_id),
                    ]
                },
            )
            assert bulk.status_code == 200
            assert bulk.json()["deleted_count"] == 2

            listed = await client.get(f"/tenants/{sample_tenant.tenant_id}/campaigns")
            assert listed.status_code == 200
            assert listed.json()["campaigns"] == []
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_upload_study_document_and_attach_to_campaign(db_session, sample_tenant):
    import io
    import zipfile

    from src.agents.researcher import run_researcher
    from tests.conftest import make_fake_providers

    # Build a minimal valid .docx in memory
    docx_buf = io.BytesIO()
    with zipfile.ZipFile(docx_buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body><w:p><w:r><w:t>Q4 Study: 38% faster onboarding across 420 teams.</w:t></w:r></w:p></w:body>"
                "</w:document>"
            ),
        )
    docx_bytes = docx_buf.getvalue()

    app.dependency_overrides[get_db] = _override_db(db_session)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            bad_resp = await client.post(
                f"/tenants/{sample_tenant.tenant_id}/proof-artifacts/upload",
                files={"file": ("malware.exe", b"MZ...", "application/octet-stream")},
            )
            assert bad_resp.status_code == 400

            up_resp = await client.post(
                f"/tenants/{sample_tenant.tenant_id}/proof-artifacts/upload",
                files={
                    "file": (
                        "onboarding_study.docx",
                        docx_bytes,
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    )
                },
                data={"artifact_type": "document"},
            )
            assert up_resp.status_code == 201
            uploaded = up_resp.json()
            assert uploaded["title"] == "onboarding_study"
            assert "38% faster onboarding" in uploaded["content_text"]

            camp_resp = await client.post(
                "/campaigns",
                json={
                    "tenant_id": str(sample_tenant.tenant_id),
                    "raw_seed": "Launch campaign from study",
                    "selected_targets": [
                        {"platform": "linkedin", "format_type": "post"},
                        {"platform": "x", "format_type": "thread"},
                    ],
                    "attached_artifact_ids": [uploaded["artifact_id"]],
                    "run_immediately": False,
                },
            )
            assert camp_resp.status_code == 201
            camp_data = camp_resp.json()
            assert camp_data["attached_artifact_ids"] == [uploaded["artifact_id"]]
            assert len(camp_data["selected_targets"]) == 2
    finally:
        app.dependency_overrides.clear()

    # Verify Researcher pulls attached study document even with empty external search
    providers = make_fake_providers({"researcher": ["{}"]}, search_results=[])
    res = await run_researcher(
        {
            "tenant_id": str(sample_tenant.tenant_id),
            "raw_seed": "Unrelated short prompt",
            "attached_artifact_ids": [uploaded["artifact_id"]],
            "domain_profile": sample_tenant.domain_profile,
        },
        providers,
        db_session,
    )
    assert len(res["evidence_ledger"]) >= 1
    assert res["evidence_ledger"][0]["proof_artifact_id"] == uploaded["artifact_id"]
    assert "38% faster onboarding" in res["evidence_ledger"][0]["statement"]
