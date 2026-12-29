"""Tests for AES-256 encryption, idempotency keys, FinOps circuit breakers, and ProviderRegistry."""
from __future__ import annotations

import pytest

from src.core.config import BillingSource, ServiceTier
from src.core.finops import BudgetExceededError, FinOpsTracker
from src.core.security import (
    compute_idempotency_key,
    decrypt_byok_keys,
    decrypt_secret,
    encrypt_byok_keys,
    encrypt_secret,
)
from src.providers.registry import ProviderRegistry
from src.providers.search_provider import DuckDuckGoAdapter, FirecrawlAdapter, TavilySearchAdapter


def test_aes256_encrypt_decrypt_roundtrip():
    secret = "sk-ant-test-secret-12345"
    cipher = encrypt_secret(secret)
    assert cipher.startswith("v1:")
    assert secret not in cipher
    assert decrypt_secret(cipher) == secret

    byok = {"openai": "sk-openai-1", "tavily": "tvly-2"}
    enc_map = encrypt_byok_keys(byok)
    assert decrypt_byok_keys(enc_map) == byok


def test_deterministic_idempotency_key():
    k1 = compute_idempotency_key("tenant-1", "camp-1", "Facebook")
    k2 = compute_idempotency_key("tenant-1", "camp-1", "facebook")
    k3 = compute_idempotency_key("tenant-1", "camp-2", "facebook")
    assert k1 == k2
    assert len(k1) == 64
    assert k1 != k3


def test_finops_circuit_breakers():
    tracker = FinOpsTracker.for_campaign(
        tenant_monthly_budget_usd=5.0,
        tenant_current_month_spend_usd=4.90,
        quality_boost=False,
    )
    tracker.record_spend("researcher", 0.05)
    with pytest.raises(BudgetExceededError):
        tracker.record_spend("creator", 0.06)

    boost_tracker = FinOpsTracker.for_campaign(
        tenant_monthly_budget_usd=20.0,
        tenant_current_month_spend_usd=0.0,
        quality_boost=True,
    )
    assert boost_tracker.campaign_budget_limit_usd == 0.50
    with pytest.raises(BudgetExceededError):
        boost_tracker.record_spend("creator", 0.55)


def test_provider_registry_tiers_and_quality_boost():
    lean_bundle = ProviderRegistry.resolve(service_tier="LEAN", quality_boost=False)
    assert lean_bundle.effective_tier == ServiceTier.LEAN
    assert isinstance(lean_bundle.search, DuckDuckGoAdapter)
    assert lean_bundle.finops.billing_source == BillingSource.PLATFORM

    boosted_bundle = ProviderRegistry.resolve(
        service_tier="LEAN",
        quality_boost=True,
        encrypted_byok_keys=encrypt_byok_keys({"tavily": "tvly-key"}),
    )
    assert boosted_bundle.effective_tier == ServiceTier.PRO
    assert isinstance(boosted_bundle.search, TavilySearchAdapter)
    assert boosted_bundle.finops.billing_source == BillingSource.TENANT_BYOK

    studio_bundle = ProviderRegistry.resolve(service_tier="STUDIO")
    assert isinstance(studio_bundle.search, FirecrawlAdapter)


def test_rss_fetch_rejects_redirects(monkeypatch):
    import httpx

    from src.providers import search_provider

    monkeypatch.setattr(
        search_provider,
        "_public_url_destination",
        lambda _: ("feeds.example.test", 443, ["93.184.216.34"]),
    )
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(302, headers={"Location": "http://127.0.0.1/private"})

    monkeypatch.setattr(
        search_provider,
        "_PinnedHTTPTransport",
        lambda *_: httpx.MockTransport(handler),
    )

    results = search_provider._parse_rss_sync("https://feeds.example.test/rss")

    assert results == []
    assert requests == ["https://feeds.example.test/rss"]


def test_rss_fetch_parses_a_non_redirect_response(monkeypatch):
    import httpx

    from src.providers import search_provider

    monkeypatch.setattr(
        search_provider,
        "_public_url_destination",
        lambda _: ("feeds.example.test", 443, ["93.184.216.34"]),
    )
    feed = b"""<?xml version="1.0"?>
    <rss version="2.0"><channel><title>Test</title><link>https://example.test</link>
    <description>Feed</description><item><title>Entry</title>
    <link>https://example.test/post</link><description>Summary</description>
    </item></channel></rss>"""
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=feed)

    monkeypatch.setattr(
        search_provider,
        "_PinnedHTTPTransport",
        lambda *_: httpx.MockTransport(handler),
    )

    results = search_provider._parse_rss_sync("https://feeds.example.test/rss")

    assert len(results) == 1
    assert results[0].title == "Entry"
    assert results[0].url == "https://example.test/post"


def test_rss_transport_pins_hostname_to_resolved_address(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from src.providers import search_provider

    feed = b"""<?xml version="1.0"?>
    <rss version="2.0"><channel><title>Test</title><link>https://example.test</link>
    <description>Feed</description><item><title>Pinned</title>
    <link>https://example.test/post</link><description>Summary</description>
    </item></channel></rss>"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(feed)))
            self.end_headers()
            self.wfile.write(feed)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(
        search_provider,
        "_public_url_destination",
        lambda _: ("feeds.example.test", server.server_port, ["127.0.0.1"]),
    )
    try:
        results = search_provider._parse_rss_sync(
            f"http://feeds.example.test:{server.server_port}/rss"
        )
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()

    assert len(results) == 1
    assert results[0].title == "Pinned"


def test_pinned_rss_backend_connects_to_validated_ip(monkeypatch):
    import httpcore

    from src.providers.search_provider import _PinnedDNSBackend

    connections: list[str] = []

    def connect_tcp(self, host, port, **kwargs):
        connections.append(host)
        return object()

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect_tcp)
    backend = _PinnedDNSBackend("feeds.example.test", ["93.184.216.34"])

    backend.connect_tcp("feeds.example.test", 443)

    assert connections == ["93.184.216.34"]
    with pytest.raises(OSError, match="differs"):
        backend.connect_tcp("attacker.example", 443)


@pytest.mark.asyncio
async def test_api_rate_limit_uses_shared_store(monkeypatch):
    import httpx

    from src.api.main import app
    from src.core.config import get_settings

    monkeypatch.setattr(get_settings(), "rate_limit_rpm", 2)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        first = await client.post("/webhooks/telegram", json={})
        second = await client.post("/webhooks/telegram", json={})
        third = await client.post("/webhooks/telegram", json={})

    assert first.status_code != 429
    assert second.status_code != 429
    assert third.status_code == 429
    assert third.headers["Retry-After"] == "60"


@pytest.mark.asyncio
async def test_api_rate_limit_fails_closed_when_store_unavailable(monkeypatch):
    import httpx
    import redis.asyncio as aioredis

    from src.api.main import app
    from src.core.config import get_settings

    monkeypatch.setattr(get_settings(), "rate_limit_rpm", 2)

    def unavailable(*args, **kwargs):
        raise ConnectionError("test outage")

    monkeypatch.setattr(aioredis, "from_url", unavailable)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.post("/webhooks/telegram", json={})

    assert response.status_code == 503
    assert response.json()["detail"] == "Rate limiting is temporarily unavailable."


@pytest.mark.asyncio
async def test_security_hardening_controls(monkeypatch):
    import io
    import zipfile

    import httpx

    from src.api.main import app
    from src.api.routes_oauth import _build_authorize_url, _verify_oauth_state
    from src.core.config import Settings, get_settings
    from src.core.doc_extractor import extract_text_from_upload, validate_image_magic_bytes
    from src.providers.search_provider import is_safe_public_url

    # 1. SSRF checks
    assert is_safe_public_url("http://127.0.0.1:8000/secret") is False
    assert is_safe_public_url("http://169.254.169.254/latest/meta-data") is False
    assert is_safe_public_url("http://10.0.0.1/internal") is False
    assert is_safe_public_url("http://localhost:11434") is False

    # 2. Forged PDF & DOCX XXE/ENTITY defense
    with pytest.raises(ValueError, match="%PDF"):
        extract_text_from_upload("fake.pdf", b"not-a-pdf")

    bad_docx = io.BytesIO()
    with zipfile.ZipFile(bad_docx, "w") as zf:
        zf.writestr("word/document.xml", '<!DOCTYPE foo [<!ENTITY xxe "bad">]><w:document/>')
    with pytest.raises(ValueError, match="ENTITY"):
        extract_text_from_upload("evil.docx", bad_docx.getvalue())

    # 3. Magic-byte image check
    assert validate_image_magic_bytes(".png", b"MZ-executable") is False
    assert validate_image_magic_bytes(".png", b"\x89PNG\r\n\x1a\nrest") is True

    # 4. Dynamic S256 PKCE for X OAuth
    settings = get_settings()
    monkeypatch.setattr(settings, "x_client_id", "x-client-1")
    from uuid import uuid4

    tid = uuid4()
    url, state = _build_authorize_url(tid, "x")
    assert "code_challenge_method=S256" in url
    assert "plain-pkce-placeholder" not in url
    parsed_tid, plat, verifier = _verify_oauth_state(state)
    assert parsed_tid == tid
    assert plat == "x"
    assert len(verifier) >= 32

    # 5. Production Telegram secret check
    prod_missing_tg_sec = Settings(
        app_env="production",
        encryption_master_key="B" * 43 + "=",
        api_key="strong-prod-api-key-1234",
        telegram_bot_token="123:ABC",
        telegram_webhook_secret="",
    )
    with pytest.raises(RuntimeError, match="TELEGRAM_WEBHOOK_SECRET"):
        prod_missing_tg_sec.validate_production_safety()

    # 6. Security headers on HTTP responses
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.get("/health")
        assert resp.status_code == 200
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("x-frame-options") == "DENY"


@pytest.mark.asyncio
async def test_oauth_state_replay_platform_mismatch_and_x_pkce(db_session, sample_tenant, monkeypatch):
    import base64
    import hashlib
    from urllib.parse import parse_qs, urlparse

    import httpx

    from src.api import routes_oauth
    from src.api.main import app
    from src.core.config import get_settings
    from src.db.session import get_db

    settings = get_settings()
    monkeypatch.setattr(settings, "linkedin_client_id", "li-id")
    monkeypatch.setattr(settings, "linkedin_client_secret", "li-sec")
    monkeypatch.setattr(settings, "x_client_id", "x-id")
    monkeypatch.setattr(settings, "x_client_secret", "x-sec")

    captured_x_token_forms: list[dict[str, str]] = []

    def fake_handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "linkedin.com/oauth/v2/accessToken" in url_str:
            return httpx.Response(200, json={"access_token": "li-tok", "expires_in": 3600})
        if "api.linkedin.com/v2/userinfo" in url_str:
            return httpx.Response(200, json={"sub": "li_user"})
        if "api.twitter.com/2/oauth2/token" in url_str:
            captured_x_token_forms.append(
                {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
            )
            return httpx.Response(200, json={"access_token": "x-tok", "expires_in": 7200})
        if "api.twitter.com/2/users/me" in url_str:
            return httpx.Response(200, json={"data": {"id": "x_user_1"}})
        return httpx.Response(404)

    monkeypatch.setattr(
        routes_oauth,
        "_new_oauth_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake_handler)),
    )

    async def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # 1. Mint LinkedIn state; reject cross-platform callback mismatch.
            li_auth = await client.get(f"/tenants/{sample_tenant.tenant_id}/oauth/linkedin/authorize")
            assert li_auth.status_code == 200
            li_state = li_auth.json()["state"]

            mismatch = await client.get(
                "/oauth/facebook/callback",
                params={"code": "c1", "state": li_state},
            )
            assert mismatch.status_code == 400

            # 2. First callback consumes LinkedIn state; second replay must fail with 400.
            ok_cb = await client.get(
                "/oauth/linkedin/callback",
                params={"code": "c1", "state": li_state},
                follow_redirects=False,
            )
            assert ok_cb.status_code == 307

            replay_cb = await client.get(
                "/oauth/linkedin/callback",
                params={"code": "c1", "state": li_state},
                follow_redirects=False,
            )
            assert replay_cb.status_code == 400
            assert "replayed" in replay_cb.json()["detail"].lower()

            # 3. X OAuth forwards exact PKCE verifier matching the S256 challenge.
            x_auth = await client.get(f"/tenants/{sample_tenant.tenant_id}/oauth/x/authorize")
            assert x_auth.status_code == 200
            x_qs = parse_qs(urlparse(x_auth.json()["authorize_url"]).query)
            x_state = x_auth.json()["state"]
            expected_challenge = x_qs["code_challenge"][0]

            x_cb = await client.get(
                "/oauth/x/callback",
                params={"code": "xcode", "state": x_state},
                follow_redirects=False,
            )
            assert x_cb.status_code == 307
            assert len(captured_x_token_forms) == 1
            sent_verifier = captured_x_token_forms[0]["code_verifier"]
            computed_challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(sent_verifier.encode("ascii")).digest())
                .decode("ascii")
                .rstrip("=")
            )
            assert computed_challenge == expected_challenge

            # 4. Signed X state lacking a PKCE verifier must be rejected.
            forged_x_state = routes_oauth._sign_oauth_state(
                sample_tenant.tenant_id, "x", pkce_verifier=""
            )
            bad_pkce = await client.get(
                "/oauth/x/callback",
                params={"code": "xcode", "state": forged_x_state},
            )
            assert bad_pkce.status_code == 400
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_webhook_replay_and_timestamp_protection(db_session, sample_tenant, monkeypatch):
    import hashlib
    import hmac
    import json
    import time

    import httpx

    from src.api import main as api_main
    from src.api import routes_campaigns
    from src.core.config import get_settings
    from src.db.session import get_db

    settings = get_settings()
    monkeypatch.setattr(settings, "comment_webhook_secret", "hook-secret-replay")
    monkeypatch.setattr(settings, "telegram_webhook_secret", "tg-secret-replay")
    monkeypatch.setattr(settings, "telegram_bot_token", "123456:fake-bot-token")

    async def fake_classify(text, providers):
        return {"category": "POSITIVE_PRAISE", "action": "NONE"}

    monkeypatch.setattr(routes_campaigns, "classify_incoming_comment", fake_classify)

    fed_updates: list[int] = []

    async def fake_feed_update(bot, update):
        fed_updates.append(update.update_id)

    monkeypatch.setattr(api_main._telegram_dp, "feed_update", fake_feed_update)

    async def override_db():
        yield db_session

    app = api_main.app
    app.dependency_overrides[get_db] = override_db
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            body = json.dumps({"comment_id": "c_dup_1", "text": "Great writeup!"}).encode()
            sig = hmac.new(b"hook-secret-replay", body, hashlib.sha256).hexdigest()

            # Stale timestamp must be rejected with 401.
            stale = await client.post(
                f"/webhooks/comments/{sample_tenant.tenant_id}/facebook",
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Webhook-Signature": sig,
                    "X-Webhook-Timestamp": str(int(time.time()) - 900),
                },
            )
            assert stale.status_code == 401

            fresh_ts = str(int(time.time()))
            first = await client.post(
                f"/webhooks/comments/{sample_tenant.tenant_id}/facebook",
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Webhook-Signature": sig,
                    "X-Webhook-Timestamp": fresh_ts,
                },
            )
            assert first.status_code == 200

            replayed = await client.post(
                f"/webhooks/comments/{sample_tenant.tenant_id}/facebook",
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Webhook-Signature": sig,
                    "X-Webhook-Timestamp": fresh_ts,
                },
            )
            assert replayed.status_code == 409

            # Telegram webhook update_id deduplication.
            tg_payload = {"update_id": 991234}
            tg1 = await client.post(
                "/webhooks/telegram",
                json=tg_payload,
                headers={"X-Telegram-Bot-Api-Secret-Token": "tg-secret-replay"},
            )
            assert tg1.status_code == 200
            assert tg1.json() == {"ok": True}

            tg2 = await client.post(
                "/webhooks/telegram",
                json=tg_payload,
                headers={"X-Telegram-Bot-Api-Secret-Token": "tg-secret-replay"},
            )
            assert tg2.status_code == 200
            assert tg2.json() == {"ok": True, "deduplicated": True}
            assert fed_updates == [991234]
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_replay_protection_fails_closed_when_redis_unavailable(
    db_session, sample_tenant, monkeypatch
):
    import hashlib
    import hmac
    import json

    import httpx
    import redis.asyncio as aioredis

    from src.api import main as api_main
    from src.api import routes_campaigns, routes_oauth
    from src.core.config import get_settings
    from src.core.security import ReplayStoreUnavailableError, consume_replay_token
    from src.db.session import get_db

    settings = get_settings()
    monkeypatch.setattr(settings, "comment_webhook_secret", "hook-outage-secret")
    monkeypatch.setattr(settings, "telegram_webhook_secret", "tg-outage-secret")
    monkeypatch.setattr(settings, "telegram_bot_token", "123456:fake-token")
    monkeypatch.setattr(settings, "linkedin_client_id", "li-id")
    monkeypatch.setattr(settings, "linkedin_client_secret", "li-sec")

    def failing_redis(*args, **kwargs):
        raise ConnectionError("Redis unavailable")

    monkeypatch.setattr(aioredis, "from_url", failing_redis)

    with pytest.raises(ReplayStoreUnavailableError):
        await consume_replay_token("oauth-state", "jti-outage")

    classified = []
    fed = []

    async def fake_classify(text, providers):
        classified.append(text)
        return {"category": "POSITIVE_PRAISE", "action": "NONE"}

    async def fake_feed(bot, update):
        fed.append(update.update_id)

    monkeypatch.setattr(routes_campaigns, "classify_incoming_comment", fake_classify)
    monkeypatch.setattr(api_main._telegram_dp, "feed_update", fake_feed)

    state = routes_oauth._sign_oauth_state(sample_tenant.tenant_id, "linkedin")

    async def override_db():
        yield db_session

    app = api_main.app
    app.dependency_overrides[get_db] = override_db
    try:
        # Simulate two independent API worker clients hitting OAuth & webhooks during Redis outage.
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://worker1") as worker1,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://worker2") as worker2,
        ):
            r1 = await worker1.get("/oauth/linkedin/callback", params={"code": "c1", "state": state})
            r2 = await worker2.get("/oauth/linkedin/callback", params={"code": "c1", "state": state})
            assert r1.status_code == 503
            assert r2.status_code == 503

            tg1 = await worker1.post(
                "/webhooks/telegram",
                json={"update_id": 7771},
                headers={"X-Telegram-Bot-Api-Secret-Token": "tg-outage-secret"},
            )
            tg2 = await worker2.post(
                "/webhooks/telegram",
                json={"update_id": 7771},
                headers={"X-Telegram-Bot-Api-Secret-Token": "tg-outage-secret"},
            )
            assert tg1.status_code == 503
            assert tg2.status_code == 503
            assert fed == []

            body = json.dumps({"comment_id": "c_outage", "text": "hello"}).encode()
            sig = hmac.new(b"hook-outage-secret", body, hashlib.sha256).hexdigest()
            cw1 = await worker1.post(
                f"/webhooks/comments/{sample_tenant.tenant_id}/facebook",
                content=body,
                headers={"Content-Type": "application/json", "X-Webhook-Signature": sig},
            )
            cw2 = await worker2.post(
                f"/webhooks/comments/{sample_tenant.tenant_id}/facebook",
                content=body,
                headers={"Content-Type": "application/json", "X-Webhook-Signature": sig},
            )
            assert cw1.status_code == 503
            assert cw2.status_code == 503
            assert classified == []
    finally:
        app.dependency_overrides.clear()


def test_docker_compose_network_and_credential_hardening():
    import re
    from pathlib import Path

    compose_text = Path("docker-compose.yml").read_text(encoding="utf-8")
    assert "postgres:postgres" not in compose_text
    assert "POSTGRES_PASSWORD: postgres" not in compose_text
    assert "redis://redis:6379/0" not in compose_text
    assert '--requirepass' in compose_text
    assert '"5432:5432"' not in compose_text.replace("127.0.0.1:${POSTGRES_PORT:-5432}:5432", "")
    assert '"6379:6379"' not in compose_text.replace("127.0.0.1:${REDIS_PORT:-6379}:6379", "")
    assert '"11434:11434"' not in compose_text.replace("127.0.0.1:${OLLAMA_PORT:-11434}:11434", "")
    assert "backend_internal" in compose_text
    assert "app_network" in compose_text
    assert ":latest" not in compose_text

    # Every image in docker-compose.yml and FROM in Dockerfiles must be digest-pinned.
    compose_images = re.findall(r"^\s*image:\s*(.+)$", compose_text, flags=re.MULTILINE)
    assert len(compose_images) == 4
    for img in compose_images:
        assert "@sha256:" in img, f"Unpinned Compose image: {img}"
    assert "--proxy-headers" in compose_text
    assert "--forwarded-allow-ips" in compose_text
    assert "Strict-Transport-Security" in Path("deploy/Caddyfile").read_text(encoding="utf-8")

    for df in ("Dockerfile", "web/Dockerfile"):
        from_lines = re.findall(r"^FROM\s+([^\s]+)", Path(df).read_text(encoding="utf-8"), flags=re.MULTILINE)
        assert from_lines
        for base in from_lines:
            assert "@sha256:" in base, f"Unpinned base image in {df}: {base}"


@pytest.mark.asyncio
async def test_draft_key_path_traversal_blocked(db_session, sample_tenant, tmp_path, monkeypatch):
    from pathlib import Path
    from urllib.parse import quote

    import httpx

    from src.api.main import app
    from src.core.config import get_settings
    from src.db.models import Campaign
    from src.db.session import get_db

    assets_dir = tmp_path / "assets"
    monkeypatch.setattr(get_settings(), "local_assets_dir", str(assets_dir))

    # Even if a malformed traversal key existed in campaign.drafts, upload must reject it.
    evil_backslash_key = "..\\..\\escaped"
    evil_slash_key = "foo/../../escaped"
    camp = Campaign(
        tenant_id=sample_tenant.tenant_id,
        raw_seed="Traversal seed",
        status="AWAITING_HITL",
        drafts={
            evil_backslash_key: {"platform": "linkedin", "format_type": "post", "body_copy": "x"},
            evil_slash_key: {"platform": "linkedin", "format_type": "post", "body_copy": "y"},
        },
    )
    db_session.add(camp)
    await db_session.commit()
    await db_session.refresh(camp)

    async def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # 1. HITL edited_drafts rejects traversal keys before persisting.
            bad_hitl = await client.post(
                f"/campaigns/{camp.campaign_id}/hitl",
                json={
                    "action": "approve",
                    "edited_drafts": {
                        "../../pwned": {"platform": "linkedin", "format_type": "post", "body_copy": "hi"}
                    },
                },
            )
            assert bad_hitl.status_code == 400

            # 2. Custom draft image upload rejects traversal/separator keys and writes nothing outside campaign dir.
            png_bytes = b"\x89PNG\r\n\x1a\nfake"
            bad_bs = await client.post(
                f"/campaigns/{camp.campaign_id}/drafts/{quote(evil_backslash_key, safe='')}/image",
                files={"file": ("evil.png", png_bytes, "image/png")},
            )
            assert bad_bs.status_code == 400

            for bad_key in ("../outside", "bad key"):
                resp = await client.post(
                    f"/campaigns/{camp.campaign_id}/drafts/{quote(bad_key, safe='')}/image",
                    files={"file": ("evil.png", png_bytes, "image/png")},
                )
                assert resp.status_code in (400, 404)

            assert not (tmp_path / "custom_escaped.png").exists()
            assert not Path(assets_dir / "custom_outside.png").exists()
            if assets_dir.exists():
                written = list(assets_dir.rglob("*"))
                assert all(p.is_dir() for p in written)
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_flux_pexels_ssrf_sri_and_srt_escaping(monkeypatch, tmp_path):
    from pathlib import Path

    import httpx

    from src.providers import image_provider, video_provider
    from src.providers.image_provider import FluxImageAdapter, PlaywrightTemplateAdapter
    from src.providers.video_provider import FFmpegLocalAdapter, _escape_ffmpeg_filter_path

    # 1. Mermaid diagram script pinned with SRI hash.
    async def _no_pw(*args, **kwargs):
        return False

    monkeypatch.setattr(PlaywrightTemplateAdapter, "_render_with_playwright", _no_pw)
    diag = await PlaywrightTemplateAdapter().render_diagram("Arch", "graph TD; A-->B;", tmp_path / "diag")
    html_text = Path(diag.file_path).read_text(encoding="utf-8")
    assert 'integrity="sha384-rbtjAdnIQE/aQJGEgXrVUlMibdfTSa4PQju4HDhN3sR2PmaKFzhEafuePsl9H/9I"' in html_text
    assert 'crossorigin="anonymous"' in html_text

    # 2. FFmpeg subtitles path escaping handles single quotes and colons.
    escaped = _escape_ffmpeg_filter_path(Path("C:/it's/dir/cap.srt"))
    assert "\\'" in escaped
    assert "\\:" in escaped

    # 3. FluxImageAdapter blocks SSRF URLs, spoofed magic bytes, and oversized streams,
    #    while accepting verified PNG bytes.
    flux_target = {"url": "http://127.0.0.1:8000/ssrf.png"}

    class _MockFalAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, **kwargs):
            return httpx.Response(
                200,
                json={"images": [{"url": flux_target["url"]}]},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(image_provider.httpx, "AsyncClient", _MockFalAsyncClient)
    flux_res = await FluxImageAdapter("fal-test-key").generate_editorial_image(
        "Architecture visual", tmp_path / "flux_ssrf"
    )
    assert flux_res.public_url is None
    assert Path(flux_res.file_path).read_bytes().startswith(b"\x89PNG")

    valid_flux_png = b"\x89PNG\r\n\x1a\n" + (b"\x02" * 32)
    monkeypatch.setattr(
        image_provider,
        "_public_url_destination",
        lambda url: ("cdn.fal.test", 443, ["93.184.216.34"]),
    )
    monkeypatch.setattr(
        image_provider.WebSearchImageAdapter,
        "_new_pinned_image_client",
        staticmethod(
            lambda host, addrs: httpx.Client(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(
                        200,
                        content=b"<html>not-a-png</html>"
                        if "spoof" in req.url.path
                        else valid_flux_png,
                        headers={"Content-Type": "image/png"},
                    )
                )
            )
        ),
    )

    flux_target["url"] = "https://cdn.fal.test/spoof.png"
    spoof_res = await FluxImageAdapter("fal-test-key").generate_editorial_image(
        "Architecture visual", tmp_path / "flux_spoof"
    )
    assert spoof_res.public_url is None

    flux_target["url"] = "https://cdn.fal.test/ok.png"
    ok_flux = await FluxImageAdapter("fal-test-key").generate_editorial_image(
        "Architecture visual", tmp_path / "flux_ok"
    )
    assert ok_flux.public_url == "https://cdn.fal.test/ok.png"
    assert ok_flux.source == "fal_flux"
    assert Path(ok_flux.file_path).read_bytes() == valid_flux_png

    # 4. Pexels B-roll downloader blocks private URLs, redirects, oversized streams,
    #    and non-MP4 payloads, while accepting valid MP4.
    assert FFmpegLocalAdapter._download_verified_broll_sync(
        "http://169.254.169.254/broll.mp4", tmp_path / "bad.mp4"
    ) is False

    monkeypatch.setattr(
        video_provider,
        "_public_url_destination",
        lambda url: ("cdn.pexels.test", 443, ["93.184.216.34"]),
    )
    monkeypatch.setattr(video_provider, "MAX_BROLL_BYTES", 32)

    def _broll_handler(req: httpx.Request) -> httpx.Response:
        if "redir" in req.url.path:
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/evil.mp4"})
        if "huge" in req.url.path:
            return httpx.Response(
                200,
                content=b"\x00\x00\x00\x18ftypmp42" + (b"\x00" * 64),
                headers={"Content-Type": "video/mp4"},
            )
        if "bad" in req.url.path:
            return httpx.Response(
                200,
                content=b"<html>not-mp4</html>",
                headers={"Content-Type": "video/mp4"},
            )
        return httpx.Response(
            200,
            content=b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00",
            headers={"Content-Type": "video/mp4"},
        )

    monkeypatch.setattr(
        FFmpegLocalAdapter,
        "_new_pinned_video_client",
        staticmethod(lambda host, addrs: httpx.Client(transport=httpx.MockTransport(_broll_handler))),
    )
    assert (
        FFmpegLocalAdapter._download_verified_broll_sync(
            "https://cdn.pexels.test/redir.mp4", tmp_path / "redir.mp4"
        )
        is False
    )
    assert (
        FFmpegLocalAdapter._download_verified_broll_sync(
            "https://cdn.pexels.test/huge.mp4", tmp_path / "huge.mp4"
        )
        is False
    )
    assert (
        FFmpegLocalAdapter._download_verified_broll_sync(
            "https://cdn.pexels.test/bad.mp4", tmp_path / "bad_payload.mp4"
        )
        is False
    )
    ok_mp4 = tmp_path / "ok.mp4"
    assert (
        FFmpegLocalAdapter._download_verified_broll_sync("https://cdn.pexels.test/ok.mp4", ok_mp4)
        is True
    )
    assert ok_mp4.read_bytes()[4:8] == b"ftyp"


@pytest.mark.asyncio
async def test_csp_hsts_and_trusted_proxy_ip_resolution(monkeypatch):
    import httpx
    from starlette.requests import Request

    from src.api.main import _resolve_client_ip, app

    def _make_req(client_host: str, xff: str = "") -> Request:
        headers = [(b"x-forwarded-for", xff.encode())] if xff else []
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/health",
            "headers": headers,
            "client": (client_host, 12345),
        }
        return Request(scope)

    # Untrusted peer cannot spoof X-Forwarded-For; trusted CIDR strips rightmost proxy hops.
    assert _resolve_client_ip(_make_req("203.0.113.5", "1.2.3.4"), ["10.0.0.0/8"]) == "203.0.113.5"
    assert (
        _resolve_client_ip(_make_req("10.1.2.3", "198.51.100.9, 10.1.2.4"), ["10.0.0.0/8"])
        == "198.51.100.9"
    )

    from src.core.config import get_settings

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Untrusted peer cannot spoof X-Forwarded-Proto to force HSTS header.
        spoofed = await client.get("/health", headers={"X-Forwarded-Proto": "https"})
        assert spoofed.status_code == 200
        assert (
            spoofed.headers.get("content-security-policy")
            == "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
        )
        assert spoofed.headers.get("strict-transport-security") is None

        # Trusted proxy peer with X-Forwarded-Proto: https emits HSTS cleanly.
        monkeypatch.setattr(get_settings(), "trusted_proxies", ["127.0.0.1"])
        proxied = await client.get("/health", headers={"X-Forwarded-Proto": "https"})
        assert proxied.status_code == 200
        assert "max-age=31536000" in (proxied.headers.get("strict-transport-security") or "")


@pytest.mark.asyncio
async def test_hitl_edited_drafts_preserves_media_assets_and_blocks_cross_tenant_paths(
    db_session, sample_tenant, tmp_path, monkeypatch
):
    from uuid import uuid4

    import httpx

    from src.api.main import app
    from src.core.config import get_settings
    from src.db.models import Campaign
    from src.db.session import get_db
    from src.publishers.base import sanitize_campaign_media_assets

    assets_dir = tmp_path / "assets"
    monkeypatch.setattr(get_settings(), "local_assets_dir", str(assets_dir))

    camp_id = uuid4()
    own_dir = assets_dir / str(camp_id) / "linkedin_post"
    other_dir = assets_dir / str(uuid4()) / "linkedin_post"
    own_dir.mkdir(parents=True, exist_ok=True)
    other_dir.mkdir(parents=True, exist_ok=True)
    own_img = own_dir / "editorial.png"
    other_img = other_dir / "other_secret.png"
    env_file = tmp_path / ".env"
    own_img.write_bytes(b"\x89PNG-OWN")
    other_img.write_bytes(b"\x89PNG-OTHER")
    env_file.write_text("SECRET=1", encoding="utf-8")

    # Unit check: sanitize_campaign_media_assets strips cross-tenant/non-media paths & private URLs.
    sanitized = sanitize_campaign_media_assets(
        [
            {"type": "png", "path": str(own_img), "mime_type": "image/png"},
            {"type": "png", "path": str(other_img), "mime_type": "image/png"},
            {"type": "png", "path": str(env_file), "public_url": "http://127.0.0.1:8000/ssrf"},
        ],
        camp_id,
        assets_dir,
    )
    assert len(sanitized) == 1
    assert sanitized[0]["path"] == str(own_img)

    # HITL endpoint ignores attacker-supplied media_assets and preserves original asset.
    camp = Campaign(
        campaign_id=camp_id,
        tenant_id=sample_tenant.tenant_id,
        raw_seed="HITL media safety",
        status="AWAITING_HITL",
        drafts={
            "linkedin:post": {
                "platform": "linkedin",
                "format_type": "post",
                "body_copy": "Original copy",
                "media_assets": [{"type": "png", "path": str(own_img), "mime_type": "image/png"}],
                "cited_claim_ids": ["C1"],
            }
        },
    )
    db_session.add(camp)
    await db_session.commit()

    async def override_db():
        yield db_session

    app.dependency_overrides[get_db] = override_db
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.post(
                f"/campaigns/{camp.campaign_id}/hitl",
                json={
                    "action": "approve",
                    "edited_drafts": {
                        "linkedin:post": {
                            "platform": "linkedin",
                            "format_type": "post",
                            "body_copy": "Edited safe copy",
                            "media_assets": [
                                {"type": "png", "path": str(other_img), "public_url": "http://127.0.0.1:8000/x"}
                            ],
                        }
                    },
                },
            )
            assert resp.status_code == 200
            li_draft = resp.json()["drafts"]["linkedin:post"]
            assert li_draft["body_copy"] == "Edited safe copy"
            assert li_draft["media_assets"] == [
                {"type": "png", "path": str(own_img), "mime_type": "image/png"}
            ]
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_publisher_rejects_untrusted_upload_urls_and_uses_bearer_reel_poll(tmp_path):
    import httpx

    from src.publishers.facebook import FacebookPublisher
    from src.publishers.linkedin import LinkedInPublisher

    png = tmp_path / "img.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n")
    mp4 = tmp_path / "reel.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")

    # 1. LinkedIn rejects untrusted uploadUrl before issuing PUT with Bearer token.
    put_called = []

    def li_bad_handler(req: httpx.Request) -> httpx.Response:
        if "initializeUpload" in str(req.url):
            return httpx.Response(
                200,
                json={"value": {"uploadUrl": "http://169.254.169.254/steal", "image": "urn:li:image:1"}},
            )
        put_called.append(str(req.url))
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(li_bad_handler)) as client:
        li = LinkedInPublisher(http_client=client)
        with pytest.raises(ValueError, match="untrusted"):
            await li.publish(
                account_id="123",
                access_token="li-secret",
                draft={"format_type": "post", "body_copy": "Hello", "media_assets": [{"path": str(png)}]},
                idempotency_key="li-bad-up",
            )
    assert put_called == []

    # 2. Facebook reel rejects untrusted upload_url before sending Authorization header.
    fb_upload_called = []

    def fb_bad_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/video_reels"):
            return httpx.Response(
                200,
                json={"video_id": "v1", "upload_url": "http://127.0.0.1:8000/steal"},
            )
        fb_upload_called.append(str(req.url))
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fb_bad_handler)) as client:
        fb = FacebookPublisher(http_client=client)
        with pytest.raises(ValueError, match="untrusted"):
            await fb.publish_reel(
                page_id="p1",
                access_token="fb-secret",
                description="Reel",
                video_path=str(mp4),
                first_comment=None,
                idempotency_key="fb-bad-up",
            )
    assert fb_upload_called == []

    # 3. Facebook reel polling uses Authorization header, not query param access_token.
    poll_urls: list[str] = []
    poll_auths: list[str | None] = []

    def fb_ok_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "upload.facebook.com" in url:
            return httpx.Response(200, json={"success": True})
        if req.url.path.endswith("/video_reels"):
            if "upload_phase=start" in req.content.decode("utf-8"):
                return httpx.Response(
                    200, json={"video_id": "v2", "upload_url": "https://upload.facebook.com/rupload/v2"}
                )
            return httpx.Response(200, json={"success": True})
        poll_urls.append(url)
        poll_auths.append(req.headers.get("authorization"))
        return httpx.Response(200, json={"status": {"video_status": "ready"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(fb_ok_handler)) as client:
        fb = FacebookPublisher(http_client=client)
        res = await fb.publish_reel(
            page_id="p1",
            access_token="fb-secret",
            description="Reel",
            video_path=str(mp4),
            first_comment=None,
            idempotency_key="fb-ok-poll",
            poll_interval_seconds=0.0,
        )
    assert res.external_post_id == "v2"
    assert len(poll_urls) == 1
    assert "access_token=" not in poll_urls[0]
    assert poll_auths == ["Bearer fb-secret"]


def test_orjson_runtime_mitigation_blocks_cve_vectors():
    import dataclasses
    from datetime import UTC, datetime
    from uuid import uuid4

    import orjson

    from src.core.orjson_guard import is_orjson_mitigated, safe_dumps, safe_loads

    assert is_orjson_mitigated() is True
    assert orjson.loads is safe_loads
    assert orjson.dumps is safe_dumps

    # 1. PYSEC-2026-4405: released memoryview must raise cleanly without UAF read.
    raw = bytearray(b'{"secret":"token"}')
    mv = memoryview(raw)
    mv.release()
    with pytest.raises((BufferError, ValueError)):
        orjson.loads(mv)

    # Valid memoryview still decodes normally.
    active_mv = memoryview(b'{"ok":true}')
    assert orjson.loads(active_mv) == {"ok": True}

    # 2. PYSEC-2026-4403: distinct keys never collide or poison subsequent loads.
    a = orjson.loads(b'{"role":"viewer","admin":false}')
    b = orjson.loads(b'{"role":"admin","admin":true}')
    assert a == {"role": "viewer", "admin": False}
    assert b == {"role": "admin", "admin": True}

    # 3. PYSEC-2026-4404 & 4406: string+number lists and deep nested arrays serialize safely.
    list_num_payload = [("item_" * 20 + str(i), i * 1000) for i in range(40)]
    dumped_ln = orjson.dumps(list_num_payload)
    assert orjson.loads(dumped_ln)[0][1] == 0
    assert orjson.loads(dumped_ln)[-1][1] == 39000

    nested: object = 1
    for _ in range(150):
        nested = [nested]
    dumped_nested = orjson.dumps(nested)
    assert dumped_nested.startswith(b"[" * 150)
    assert dumped_nested.endswith(b"]" * 150)

    # 4. Option flags, UUID, dataclass, Fragment, strict UTF-8 surrogates remain compatible.
    @dataclasses.dataclass
    class _SampleDC:
        uid: object
        created: datetime

    tid = uuid4()
    dt_val = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
    dc_bytes = orjson.dumps(
        _SampleDC(uid=tid, created=dt_val),
        option=orjson.OPT_UTC_Z | orjson.OPT_SORT_KEYS,
    )
    decoded = orjson.loads(dc_bytes)
    assert decoded == {"created": "2026-12-29T10:00:00Z", "uid": str(tid)}

    with pytest.raises(orjson.JSONDecodeError):
        orjson.loads("\"\ud800\"")

    frag = orjson.Fragment(b'{"raw":1}')
    assert orjson.dumps(frag) == b'{"raw":1}'
