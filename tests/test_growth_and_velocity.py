"""Tests for early velocity comment links, webhook alerts, voice calibration, trends, OAuth flow, image swap & scheduling."""
from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from src.api.main import app
from src.core.config import get_settings
from src.db.models import Campaign, CommentReply, PublishedPost, TenantOAuthToken
from src.db.session import get_db
from src.providers.image_provider import PlaywrightTemplateAdapter, extract_metric_highlights
from src.workers import tasks
from tests.conftest import make_fake_providers


def _override_db(session):
    async def _get():
        yield session

    return _get


@pytest.mark.asyncio
async def test_early_velocity_alert_sends_direct_comment_links(db_session, sample_tenant, monkeypatch):
    from src.api import telegram_bot

    sample_tenant.telegram_chat_id = "5089360041"
    camp = Campaign(tenant_id=sample_tenant.tenant_id, raw_seed="Velocity seed", status="PUBLISHED")
    db_session.add(camp)
    await db_session.commit()
    await db_session.refresh(camp)

    post = PublishedPost(
        tenant_id=sample_tenant.tenant_id,
        campaign_id=camp.campaign_id,
        platform="x",
        format_type="single_post",
        idempotency_key="vel-idem-1",
        external_post_id="192837465",
        published_copy="Early viral X post",
        published_at=datetime.now(UTC) - timedelta(minutes=45),
    )
    reply = CommentReply(
        tenant_id=sample_tenant.tenant_id,
        platform="x",
        comment_id="99887766",
        comment_text="How did you tune ef_search?",
        suggested_reply="ef_search=64 gave the best latency/recall balance.",
        status="QUEUED",
    )
    tok = TenantOAuthToken(
        tenant_id=sample_tenant.tenant_id,
        platform="x",
        platform_account_id="x_acc_1",
        encrypted_access_token=b"\x00" * 32,  # mocked away below
        status="ACTIVE",
    )
    db_session.add_all([post, reply, tok])
    await db_session.commit()

    class _StubXPub:
        async def fetch_post_metrics(self, post_id, access_token):
            return {"impressions": 650, "reactions": 18, "comments": 4, "shares": 3}

    monkeypatch.setitem(tasks.PUBLISHERS, "x", _StubXPub())
    monkeypatch.setattr(tasks, "decrypt_secret", lambda _: "xtok")

    sent_payloads: list[tuple[str, str, object]] = []

    async def fake_send(chat_id, text, reply_markup=None):
        sent_payloads.append((chat_id, text, reply_markup))
        return True

    monkeypatch.setattr(telegram_bot, "_send_telegram_message", fake_send)

    class _Ctx:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(tasks, "get_session_factory", lambda: lambda: _Ctx())

    res1 = await tasks.early_velocity_check_task()
    assert res1 == {"checked": 1, "velocity_alerts_sent": 1}
    assert len(sent_payloads) == 1
    _, body, markup = sent_payloads[0]
    assert "Early Velocity Alert (X)" in body
    urls = [btn.url for row in markup.inline_keyboard for btn in row if btn.url]
    assert "https://x.com/i/web/status/192837465" in urls
    assert "https://x.com/i/web/status/99887766" in urls

    # Second run skips already-alerted post
    res2 = await tasks.early_velocity_check_task()
    assert res2 == {"checked": 0, "velocity_alerts_sent": 0}


@pytest.mark.asyncio
async def test_webhook_challenge_and_comment_url_alert(db_session, sample_tenant, monkeypatch):
    from src.api import routes_campaigns, telegram_bot

    settings = get_settings()
    monkeypatch.setattr(settings, "comment_webhook_secret", "hook-secret-123")
    monkeypatch.setattr(
        routes_campaigns.ProviderRegistry,
        "resolve",
        lambda **kwargs: make_fake_providers(
            {"moderator": [json.dumps({"category": "QUESTION", "suggested_reply": "Yes, PG16 works!"})]}
        ),
    )
    sample_tenant.telegram_chat_id = "5089360041"
    await db_session.commit()

    alerts: list[tuple[str, str | None]] = []

    async def fake_alert(chat_id, reply, comment_url):
        alerts.append((reply.comment_id, comment_url))
        return True

    monkeypatch.setattr(telegram_bot, "send_comment_reply_alert", fake_alert)

    app.dependency_overrides[get_db] = _override_db(db_session)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            verify = await client.get(
                f"/webhooks/comments/{sample_tenant.tenant_id}/facebook",
                params={
                    "hub.mode": "subscribe",
                    "hub.verify_token": "hook-secret-123",
                    "hub.challenge": "98765",
                },
            )
            assert verify.status_code == 200
            assert verify.text == "98765"

            raw_body = json.dumps({"comment_id": "111_222", "text": "Does it work on PG16?"}).encode()
            sig = hmac.new(b"hook-secret-123", raw_body, hashlib.sha256).hexdigest()
            post_resp = await client.post(
                f"/webhooks/comments/{sample_tenant.tenant_id}/facebook",
                content=raw_body,
                headers={"Content-Type": "application/json", "X-Webhook-Signature": sig},
            )
            assert post_resp.status_code == 200
            data = post_resp.json()
            assert data["comment_url"] == "https://www.facebook.com/111?comment_id=222"
            assert alerts == [("111_222", "https://www.facebook.com/111?comment_id=222")]

            q_resp = await client.get(f"/tenants/{sample_tenant.tenant_id}/reply-queue")
            assert q_resp.status_code == 200
            assert q_resp.json()[0]["comment_url"] == "https://www.facebook.com/111?comment_id=222"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_voice_calibration_best_time_schedule_and_trends(db_session, sample_tenant, monkeypatch):
    from src.agents.trend_watcher import scan_trends_for_tenant
    from src.providers import registry

    providers = make_fake_providers()
    monkeypatch.setattr(registry.ProviderRegistry, "resolve", lambda **kwargs: providers)
    trends = await scan_trends_for_tenant(db_session, sample_tenant, providers)
    assert len(trends) == 1
    assert "Benchmark Report 2026" in trends[0]["title"]

    app.dependency_overrides[get_db] = _override_db(db_session)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            t_list = await client.get(f"/tenants/{sample_tenant.tenant_id}/trends")
            assert t_list.status_code == 200
            assert len(t_list.json()["suggestions"]) == 1

            voice = await client.post(
                f"/tenants/{sample_tenant.tenant_id}/voice/calibrate",
                json={
                    "samples": [
                        "42% lower p95 latency.\n\n→ Tune m=16\n→ Keep HNSW warm\n\nWhat did you benchmark?",
                        "Dual writes silently break RAG.\n\n→ Keep vectors in Postgres\n\nWhich tradeoff surprised you?",
                    ]
                },
            )
            assert voice.status_code == 200
            v_data = voice.json()
            assert v_data["voice_profile"]["uses_indented_bullets"] is True
            assert v_data["voice_profile"]["uses_question_cta"] is True

            sched_resp = await client.post(
                "/campaigns",
                json={
                    "tenant_id": str(sample_tenant.tenant_id),
                    "raw_seed": "Auto-scheduled staggered test",
                    "selected_targets": [
                        {"platform": "linkedin", "format_type": "post"},
                        {"platform": "x", "format_type": "single_post"},
                    ],
                    "auto_schedule_best_time": True,
                    "stagger_minutes": 90,
                },
            )
            assert sched_resp.status_code == 201
            camp = sched_resp.json()
            assert camp["status"] == "SCHEDULED"
            assert camp["scheduled_at"] is not None
            assert camp["gate_reports"]["stagger_minutes"] == 90
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_metric_card_and_custom_draft_image_swap(db_session, sample_tenant, monkeypatch, tmp_path):
    async def _no_pw(*args, **kwargs):
        return False

    monkeypatch.setattr(PlaywrightTemplateAdapter, "_render_with_playwright", _no_pw)
    tiles = extract_metric_highlights(["Pgvector HNSW cut p95 latency by 42% and saved $180/mo."])
    assert tiles and tiles[0]["metric"] == "42%"

    img_res = await PlaywrightTemplateAdapter().render_metric_card("Latency Cut", tiles, tmp_path / "m")
    assert img_res.mime_type == "image/png"
    assert img_res.file_path.endswith("metric_card.png")

    settings = get_settings()
    monkeypatch.setattr(settings, "local_assets_dir", str(tmp_path / "assets"))

    camp = Campaign(
        tenant_id=sample_tenant.tenant_id,
        raw_seed="Swap image seed",
        status="AWAITING_HITL",
        drafts={
            "linkedin:post": {
                "platform": "linkedin",
                "format_type": "post",
                "body_copy": "Clean post body",
                "media_assets": [],
                "cited_claim_ids": ["C1"],
            }
        },
    )
    db_session.add(camp)
    await db_session.commit()
    await db_session.refresh(camp)

    app.dependency_overrides[get_db] = _override_db(db_session)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            swap = await client.post(
                f"/campaigns/{camp.campaign_id}/drafts/linkedin:post/image",
                files={"file": ("custom_chart.png", b"\x89PNG\r\n\x1a\nfake", "image/png")},
            )
            assert swap.status_code == 200
            asset = swap.json()["drafts"]["linkedin:post"]["media_assets"][0]
            assert asset["filename"] == "custom_linkedin_post.png"

            served = await client.get(f"/campaigns/{camp.campaign_id}/media/custom_linkedin_post.png")
            assert served.status_code == 200
            assert served.content.startswith(b"\x89PNG")
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_oauth_authorize_url_and_callback_flow(db_session, sample_tenant, monkeypatch):
    from src.api import routes_oauth

    settings = get_settings()
    monkeypatch.setattr(settings, "linkedin_client_id", "li-app-id")
    monkeypatch.setattr(settings, "linkedin_client_secret", "li-app-sec")

    def fake_handler(request: httpx.Request) -> httpx.Response:
        if "accessToken" in str(request.url):
            return httpx.Response(200, json={"access_token": "tok-live-1", "refresh_token": "ref-1", "expires_in": 3600})
        return httpx.Response(200, json={"sub": "user99"})

    monkeypatch.setattr(
        routes_oauth,
        "_new_oauth_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake_handler)),
    )

    app.dependency_overrides[get_db] = _override_db(db_session)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            auth_resp = await client.get(f"/tenants/{sample_tenant.tenant_id}/oauth/linkedin/authorize")
            assert auth_resp.status_code == 200
            state = auth_resp.json()["state"]
            assert "linkedin.com/oauth/v2/authorization" in auth_resp.json()["authorize_url"]

            cb_resp = await client.get(
                "/oauth/linkedin/callback",
                params={"code": "code-xyz", "state": state},
                follow_redirects=False,
            )
            assert cb_resp.status_code == 307
            assert "connected=linkedin" in cb_resp.headers["location"]

            oauth_list = await client.get(f"/tenants/{sample_tenant.tenant_id}/oauth")
            assert oauth_list.status_code == 200
            assert oauth_list.json()[0]["platform_account_id"] == "urn:li:person:user99"
    finally:
        app.dependency_overrides.clear()
