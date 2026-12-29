"""Tests for production hardening, social formatting, guaranteed images, OAuth refresh, and strategy loop."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from src.api.main import app
from src.core.config import Settings, get_settings
from src.core.security import decrypt_secret, encrypt_secret
from src.db.models import Campaign, PublishedPost, Tenant, TenantOAuthToken
from src.db.session import get_db
from src.providers.image_provider import PlaywrightTemplateAdapter
from src.publishers.facebook import FacebookPublisher
from src.publishers.linkedin import LinkedInPublisher
from src.publishers.x_twitter import XTwitterPublisher
from tests.conftest import make_fake_providers


def _override_db(session):
    async def _get():
        yield session

    return _get


def test_production_safety_validation():
    bad_prod = Settings(app_env="production", api_key="", encryption_master_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
    with pytest.raises(RuntimeError, match="ENCRYPTION_MASTER_KEY"):
        bad_prod.validate_production_safety()

    missing_key = Settings(
        app_env="production",
        api_key="",
        encryption_master_key="BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB=",
    )
    with pytest.raises(RuntimeError, match="API_KEY"):
        missing_key.validate_production_safety()

    exposed_dev = Settings(app_env="development", api_host="0.0.0.0", api_key="")
    with pytest.raises(RuntimeError, match="API_KEY"):
        exposed_dev.validate_production_safety()

    no_tg_secret = Settings(
        app_env="production",
        api_key="prod-secret-key-1234",
        encryption_master_key="BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB=",
        telegram_bot_token="12345:bot-token",
        telegram_webhook_secret="",
    )
    with pytest.raises(RuntimeError, match="TELEGRAM_WEBHOOK_SECRET"):
        no_tg_secret.validate_production_safety()

    default_db_prod = Settings(
        app_env="production",
        api_key="prod-secret-key-1234",
        encryption_master_key="BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB=",
        telegram_bot_token="",
        telegram_webhook_secret="",
        database_url="postgresql+asyncpg://postgres:postgres@localhost:5432/social_agent",
        redis_url="redis://:strong-redis-pass@localhost:6379/0",
    )
    with pytest.raises(RuntimeError, match="PostgreSQL credentials"):
        default_db_prod.validate_production_safety()

    no_redis_pw_prod = Settings(
        app_env="production",
        api_key="prod-secret-key-1234",
        encryption_master_key="BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB=",
        telegram_bot_token="",
        telegram_webhook_secret="",
        database_url="postgresql+asyncpg://social_agent:strong-db-pass@localhost:5432/social_agent",
        langgraph_pg_uri="postgresql://social_agent:strong-db-pass@localhost:5432/social_agent",
        redis_url="redis://localhost:6379/0",
    )
    with pytest.raises(RuntimeError, match="REDIS_URL"):
        no_redis_pw_prod.validate_production_safety()

    ok_prod = Settings(
        app_env="production",
        api_key="prod-secret-key-1234",
        encryption_master_key="BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB=",
        telegram_bot_token="12345:bot-token",
        telegram_webhook_secret="prod-webhook-secret",
        database_url="postgresql+asyncpg://social_agent:strong-db-pass@localhost:5432/social_agent",
        langgraph_pg_uri="postgresql://social_agent:strong-db-pass@localhost:5432/social_agent",
        redis_url="redis://:strong-redis-pass@localhost:6379/0",
        public_base_url="https://api.example.com",
        frontend_base_url="https://studio.example.com",
        cors_origins=["https://studio.example.com"],
    )
    ok_prod.validate_production_safety()

    with pytest.raises(RuntimeError, match="CORS_ORIGINS"):
        ok_prod.model_copy(update={"cors_origins": ["*"]}).validate_production_safety()
    with pytest.raises(RuntimeError, match="PUBLIC_BASE_URL"):
        ok_prod.model_copy(update={"public_base_url": "http://api.example.com"}).validate_production_safety()


@pytest.mark.asyncio
async def test_per_tenant_token_scoping_and_access_enforcement(db_session, sample_tenant, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "api_key", "admin-secret")

    tenant_b = Tenant(
        name="Other Workspace",
        domain_profile=sample_tenant.domain_profile,
        style_dna=sample_tenant.style_dna,
        compliance_profile=sample_tenant.compliance_profile,
    )
    db_session.add(tenant_b)
    await db_session.commit()
    await db_session.refresh(tenant_b)

    camp_b = Campaign(tenant_id=tenant_b.tenant_id, raw_seed="Tenant B secret")
    db_session.add(camp_b)
    await db_session.commit()
    await db_session.refresh(camp_b)

    app.dependency_overrides[get_db] = _override_db(db_session)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            tok_resp = await client.post(
                f"/tenants/{sample_tenant.tenant_id}/access-token",
                headers={"X-API-Key": "admin-secret"},
            )
            assert tok_resp.status_code == 200
            tok = tok_resp.json()["access_token"]
            assert tok.startswith("sa_ten_")

            # Tenant-scoped caller sees only their own tenant
            list_t = await client.get("/tenants", headers={"Authorization": f"Bearer {tok}"})
            assert list_t.status_code == 200
            assert [row["tenant_id"] for row in list_t.json()] == [str(sample_tenant.tenant_id)]

            # Allowed on own tenant
            own = await client.get(
                f"/tenants/{sample_tenant.tenant_id}/campaigns",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert own.status_code == 200

            # Forbidden on Tenant B routes and Tenant B campaigns
            other_tenant = await client.get(
                f"/tenants/{tenant_b.tenant_id}/campaigns",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert other_tenant.status_code == 403

            other_camp = await client.get(
                f"/campaigns/{camp_b.campaign_id}",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert other_camp.status_code == 403

            bulk_other = await client.post(
                "/campaigns/bulk-delete",
                json={"campaign_ids": [str(camp_b.campaign_id)]},
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert bulk_other.status_code == 403
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_cron_auto_refreshes_expiring_oauth_token(db_session, sample_tenant, monkeypatch):
    from src.publishers import oauth_refresh
    from src.workers import cron

    settings = get_settings()
    monkeypatch.setattr(settings, "linkedin_client_id", "li-client")
    monkeypatch.setattr(settings, "linkedin_client_secret", "li-secret")

    tok = TenantOAuthToken(
        tenant_id=sample_tenant.tenant_id,
        platform="linkedin",
        platform_account_id="urn:li:person:1",
        encrypted_access_token=encrypt_secret("old-access"),
        encrypted_refresh_token=encrypt_secret("refresh-123"),
        expires_at=datetime.now(UTC) + timedelta(hours=4),
        status="ACTIVE",
    )
    db_session.add(tok)
    await db_session.commit()

    def li_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "access_token": "fresh-access-token",
                "refresh_token": "fresh-refresh-token",
                "expires_in": 3600,
            },
        )

    orig_refresh = oauth_refresh.refresh_oauth_token

    async def mocked_refresh(**kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(li_handler)) as client:
            return await orig_refresh(**kwargs, http_client=client)

    class _SessionCtx:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(cron, "get_session_factory", lambda: lambda: _SessionCtx())
    monkeypatch.setattr(cron, "refresh_oauth_token", mocked_refresh)

    res = await cron.scan_expiring_tokens()
    assert res["refreshed"] == 1
    assert res["flagged_expiring_soon"] == 0
    await db_session.refresh(tok)
    assert tok.status == "ACTIVE"
    assert decrypt_secret(tok.encrypted_access_token) == "fresh-access-token"


@pytest.mark.asyncio
async def test_publisher_retry_on_429_and_image_attachments(tmp_path):
    img = tmp_path / "visual.png"
    from src.providers.image_provider import _write_fallback_card_png

    _write_fallback_card_png(img, width=20, height=12)
    assert img.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    attempts = {"posts": 0}

    def li_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "initializeUpload" in url:
            return httpx.Response(
                200,
                json={"value": {"uploadUrl": "https://upload.linkedin.test/put", "image": "urn:li:image:9"}},
            )
        if "upload.linkedin.test" in url:
            return httpx.Response(201)
        if url.endswith("/posts"):
            attempts["posts"] += 1
            if attempts["posts"] == 1:
                return httpx.Response(429, headers={"Retry-After": "0"})
            return httpx.Response(201, headers={"x-restli-id": "urn:li:share:ok"}, json={"id": "urn:li:share:ok"})
        if "socialActions" in url:
            return httpx.Response(201, json={"id": "urn:li:comment:1"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(li_handler)) as client:
        li = LinkedInPublisher(http_client=client)
        out = await li.publish(
            account_id="123",
            access_token="tok",
            draft={
                "format_type": "post",
                "body_copy": "Clean mobile post",
                "first_comment": "Full benchmark link here",
                "media_assets": [{"path": str(img)}],
            },
            idempotency_key="idem-li-429",
        )
        assert attempts["posts"] == 2
        assert out.external_post_id == "urn:li:share:ok"
        assert out.first_comment_id == "urn:li:comment:1"

    # Facebook page_post with image uses /photos + /feed
    fb_paths: list[str] = []

    def fb_handler(request: httpx.Request) -> httpx.Response:
        fb_paths.append(request.url.path)
        if request.url.path.endswith("/photos"):
            return httpx.Response(200, json={"id": "ph_99"})
        return httpx.Response(200, json={"id": "page_post_99"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(fb_handler)) as client:
        fb = FacebookPublisher(http_client=client)
        fb_out = await fb.publish(
            account_id="pg_1",
            access_token="tok",
            draft={"format_type": "page_post", "body_copy": "Visual post", "media_assets": [{"path": str(img)}]},
            idempotency_key="idem-fb-img",
        )
        assert fb_out.external_post_id == "page_post_99"
        assert any(p.endswith("/photos") for p in fb_paths)

    # X single_post attaches media_id from /1.1/media/upload.json
    x_bodies: list[dict] = []

    def x_handler(request: httpx.Request) -> httpx.Response:
        if "media/upload.json" in str(request.url):
            return httpx.Response(200, json={"media_id_string": "777"})
        x_bodies.append(json.loads(request.content.decode()))
        return httpx.Response(201, json={"data": {"id": "tw_777"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(x_handler)) as client:
        xp = XTwitterPublisher(http_client=client)
        x_out = await xp.publish(
            account_id="x1",
            access_token="xtok",
            draft={"format_type": "single_post", "body_copy": "Post with chart", "media_assets": [{"path": str(img)}]},
            idempotency_key="idem-x-img",
        )
        assert x_out.external_post_id == "tw_777"
        assert x_bodies[0]["media"]["media_ids"] == ["777"]


@pytest.mark.asyncio
async def test_social_formatting_hashtags_and_guaranteed_image(monkeypatch, tmp_path):
    from src.agents import creator
    from src.agents.creator import run_creator

    monkeypatch.setattr(PlaywrightTemplateAdapter, "_render_with_playwright", lambda *a, **k: _false_coro())

    class _FakeStorage:
        def upload_file(self, local_path, object_key, content_type):
            return f"https://cdn.test/{object_key}"

    monkeypatch.setattr(creator, "AssetStorage", _FakeStorage)

    providers = make_fake_providers(
        {
            "creator": [
                json.dumps(
                    {
                        "body_copy": "**Bold Heading**\n- First point with numbers: 42% faster\n- Second indented point\n\nWhat tradeoff did your team hit?",
                        "hashtags": ["pgvector", "PostgreSQL", "VectorDB"],
                        "cited_claim_ids": ["C1"],
                    }
                )
            ]
        }
    )
    out = await run_creator(
        {
            "tenant_id": "t-fmt",
            "campaign_id": "c-fmt",
            "raw_seed": "pgvector performance",
            "selected_targets": [{"platform": "linkedin", "format_type": "post"}],
            "evidence_ledger": [{"claim_id": "C1", "statement": "42% faster", "source_url": "https://ex.com"}],
            "selected_angle": {"thesis": "42% faster pgvector tuning", "hook_variants": {}, "blueprints": {}},
            "style_dna": {"forbidden_phrases": []},
            "domain_profile": {"archetype": "solo_creator", "vertical": "databases"},
        },
        providers,
    )
    li = out["drafts"]["linkedin:post"]
    assert "**" not in li["body_copy"]
    assert "→ First point" in li["body_copy"]
    assert "#Pgvector #PostgreSQL #VectorDB" in li["body_copy"]
    assert li["hashtags"] == ["#Pgvector", "#PostgreSQL", "#VectorDB"]
    assert len(li["media_assets"]) == 1
    assert li["media_assets"][0]["mime_type"] == "image/png"
    assert Path(li["media_assets"][0]["path"]).exists()


async def _false_coro() -> bool:
    return False


@pytest.mark.asyncio
async def test_post_analysis_strategy_evaluation_and_reimplementation(db_session, sample_tenant):
    camp = Campaign(
        tenant_id=sample_tenant.tenant_id,
        raw_seed="PostgreSQL HNSW benchmarks",
        status="PUBLISHED",
        selected_targets=[{"platform": "linkedin", "format_type": "post"}],
        drafts={
            "linkedin:post": {
                "platform": "linkedin",
                "format_type": "post",
                "body_copy": "Hook line\n\nBody text.",
                "media_assets": [{"type": "png", "path": "x.png"}],
            }
        },
        selected_angle={"thesis": "HNSW wins", "angle_type": "teardown"},
    )
    db_session.add(camp)
    await db_session.commit()
    await db_session.refresh(camp)

    winner = PublishedPost(
        tenant_id=sample_tenant.tenant_id,
        campaign_id=camp.campaign_id,
        platform="linkedin",
        format_type="post",
        idempotency_key="strat-win-1",
        external_post_id="urn:1",
        published_copy="Short punchy hook under 180 chars.\n\nConcrete 42% metric.\n\nWhat did you measure?\n\n#pgvector #SQL #RAG",
        metrics_24h={"impressions": 1000, "reactions": 50, "comments": 15, "shares": 10},
        is_outlier_winner=True,
    )
    weak = PublishedPost(
        tenant_id=sample_tenant.tenant_id,
        campaign_id=camp.campaign_id,
        platform="x",
        format_type="single_post",
        idempotency_key="strat-weak-1",
        external_post_id="tw:2",
        published_copy="Generic post without a question CTA",
        metrics_24h={"impressions": 1000, "reactions": 2, "comments": 0, "shares": 0},
        is_outlier_winner=False,
    )
    db_session.add_all([winner, weak])
    await db_session.commit()
    await db_session.refresh(winner)
    await db_session.refresh(weak)

    app.dependency_overrides[get_db] = _override_db(db_session)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            eval_resp = await client.post(f"/tenants/{sample_tenant.tenant_id}/strategy/evaluate")
            assert eval_resp.status_code == 200
            report = eval_resp.json()
            assert report["outlier_count"] == 1
            assert report["underperforming_count"] == 1
            assert "linkedin:post" in report["adjusted_strategy"]["top_performing_formats"]

            await db_session.refresh(sample_tenant)
            assert "adaptive_strategy" in sample_tenant.domain_profile

            reimpl_resp = await client.post(
                f"/tenants/{sample_tenant.tenant_id}/strategy/reimplement/{weak.post_id}",
                json={"mode": "reimplement_underperformer", "run_immediately": False},
            )
            assert reimpl_resp.status_code == 201
            new_camp = reimpl_resp.json()
            assert "Strategy Re-implementation:" in new_camp["raw_seed"]
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_lean_tier_web_image_search_and_fallback(monkeypatch, tmp_path):
    from pathlib import Path

    import httpx

    from src.providers import image_provider
    from src.providers.image_provider import PlaywrightTemplateAdapter, WebSearchImageAdapter
    from src.providers.registry import ProviderRegistry

    bundle = ProviderRegistry.resolve(service_tier="LEAN")
    assert isinstance(bundle.image, WebSearchImageAdapter)
    assert isinstance(bundle.image, PlaywrightTemplateAdapter)

    # Allow two mocked public image domains while still rejecting loopback/private SSRF targets.
    real_dest = image_provider._public_url_destination

    def fake_dest(url: str):
        if "images.example.test" in url:
            return ("images.example.test", 443, ["93.184.216.34"])
        return real_dest(url)

    monkeypatch.setattr(image_provider, "_public_url_destination", fake_dest)

    # First URL is private SSRF target (blocked before HTTP), second returns HTML (rejected by magic bytes),
    # third returns valid PNG bytes and is saved cleanly.
    candidate_urls = [
        "http://127.0.0.1:8000/secret.png",
        "https://images.example.test/not-an-image",
        "https://images.example.test/photo-ok",
    ]
    monkeypatch.setattr(
        WebSearchImageAdapter,
        "_ddgs_images_sync",
        staticmethod(lambda query, max_results=6: candidate_urls),
    )

    valid_png = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 32)
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if request.url.path == "/not-an-image":
            return httpx.Response(200, content=b"<html>blocked</html>", headers={"Content-Type": "image/png"})
        return httpx.Response(200, content=valid_png, headers={"Content-Type": "image/png"})

    monkeypatch.setattr(
        WebSearchImageAdapter,
        "_new_pinned_image_client",
        staticmethod(
            lambda host, addrs: httpx.Client(transport=httpx.MockTransport(handler))
        ),
    )

    res = await bundle.image.generate_editorial_image(
        "PostgreSQL vector indexing benchmarks https://example.com/blog",
        tmp_path / "web_hit",
    )
    assert seen_urls == [
        "https://images.example.test/not-an-image",
        "https://images.example.test/photo-ok",
    ]
    assert res.format_type == "png"
    assert res.mime_type == "image/png"
    assert Path(res.file_path).read_bytes() == valid_png

    # When web search finds no usable images, gracefully falls back to local Playwright/card PNG.
    monkeypatch.setattr(
        WebSearchImageAdapter,
        "_ddgs_images_sync",
        staticmethod(lambda query, max_results=6: []),
    )
    monkeypatch.setattr(
        PlaywrightTemplateAdapter,
        "_render_with_playwright",
        lambda *a, **k: _false_coro(),
    )
    fb = await bundle.image.generate_editorial_image("Offline topic", tmp_path / "offline")
    assert fb.format_type == "png"
    assert Path(fb.file_path).read_bytes().startswith(b"\x89PNG")


@pytest.mark.asyncio
async def test_creator_lean_prefers_web_search_and_media_draft_key_scoping(
    db_session, sample_tenant, monkeypatch, tmp_path
):
    from pathlib import Path

    import httpx

    from src.agents import creator
    from src.agents.creator import run_creator
    from src.api.main import app
    from src.db.models import Campaign
    from src.db.session import get_db
    from src.providers import image_provider
    from src.providers.image_provider import WebSearchImageAdapter

    assets_dir = tmp_path / "assets"
    settings = get_settings()
    monkeypatch.setattr(settings, "local_assets_dir", str(assets_dir))
    monkeypatch.setattr(settings, "api_key", "ui-secret-key")
    monkeypatch.setattr(
        image_provider,
        "_public_url_destination",
        lambda url: ("images.example.test", 443, ["93.184.216.34"]),
    )
    monkeypatch.setattr(
        WebSearchImageAdapter,
        "_ddgs_images_sync",
        staticmethod(lambda query, max_results=6: ["https://images.example.test/li-photo"]),
    )
    web_png = b"\x89PNG\r\n\x1a\n" + (b"\x01" * 32)
    monkeypatch.setattr(
        WebSearchImageAdapter,
        "_new_pinned_image_client",
        staticmethod(
            lambda host, addrs: httpx.Client(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(200, content=web_png, headers={"Content-Type": "image/png"})
                )
            )
        ),
    )

    class _FakeStorage:
        def upload_file(self, local_path, object_key, content_type):
            return str(local_path)

    monkeypatch.setattr(creator, "AssetStorage", _FakeStorage)

    providers = make_fake_providers(
        {
            "creator": [
                json.dumps(
                    {
                        "body_copy": "Vector indexing benchmark notes.",
                        "hashtags": ["PostgreSQL"],
                        "cited_claim_ids": ["C1"],
                    }
                )
            ]
        }
    )
    providers.image = WebSearchImageAdapter()

    # Even with numeric metrics in EvidenceLedger, LEAN prefers WebSearchImageAdapter over metric card.
    out = await run_creator(
        {
            "tenant_id": str(sample_tenant.tenant_id),
            "campaign_id": "camp-web-preview",
            "raw_seed": "pgvector tuning",
            "selected_targets": [{"platform": "linkedin", "format_type": "post"}],
            "evidence_ledger": [{"claim_id": "C1", "statement": "42% lower p95 latency"}],
            "selected_angle": {"thesis": "42% lower p95 latency", "hook_variants": {}, "blueprints": {}},
            "style_dna": {"forbidden_phrases": []},
            "domain_profile": {"archetype": "solo_creator", "vertical": "databases"},
        },
        providers,
    )
    li_asset = out["drafts"]["linkedin:post"]["media_assets"][0]
    assert li_asset["source"] == "web_search"
    assert Path(li_asset["path"]).read_bytes() == web_png

    # Media serving resolves per-draft_key without collisions and rejects invalid draft_key.
    camp = Campaign(tenant_id=sample_tenant.tenant_id, raw_seed="Media scope", status="AWAITING_HITL")
    db_session.add(camp)
    await db_session.commit()
    await db_session.refresh(camp)

    li_dir = assets_dir / str(camp.campaign_id) / "linkedin_post"
    x_dir = assets_dir / str(camp.campaign_id) / "x_single_post"
    li_dir.mkdir(parents=True, exist_ok=True)
    x_dir.mkdir(parents=True, exist_ok=True)
    (li_dir / "editorial.png").write_bytes(b"\x89PNG-LI")
    (x_dir / "editorial.png").write_bytes(b"\x89PNG-X")

    app.dependency_overrides[get_db] = _override_db(db_session)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            unauth = await client.get(f"/campaigns/{camp.campaign_id}/media/editorial.png?draft_key=linkedin:post")
            assert unauth.status_code == 401

            r_li = await client.get(
                f"/campaigns/{camp.campaign_id}/media/editorial.png",
                params={"draft_key": "linkedin:post"},
                headers={"X-API-Key": "ui-secret-key"},
            )
            assert r_li.status_code == 200
            assert r_li.content == b"\x89PNG-LI"

            r_x = await client.get(
                f"/campaigns/{camp.campaign_id}/media/editorial.png",
                params={"draft_key": "x:single_post"},
                headers={"X-API-Key": "ui-secret-key"},
            )
            assert r_x.status_code == 200
            assert r_x.content == b"\x89PNG-X"

            r_bad = await client.get(
                f"/campaigns/{camp.campaign_id}/media/editorial.png",
                params={"draft_key": "../evil"},
                headers={"X-API-Key": "ui-secret-key"},
            )
            assert r_bad.status_code == 400
    finally:
        app.dependency_overrides.clear()
