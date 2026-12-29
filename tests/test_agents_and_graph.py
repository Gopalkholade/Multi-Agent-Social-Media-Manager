"""Tests for all 7 agents and the LangGraph bounded retry workflow."""
from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from langgraph.types import Command

from src.agents.auditor import run_auditor
from src.agents.creator import run_creator
from src.agents.formatter import run_formatter
from src.agents.graph import build_campaign_graph
from src.agents.legal_checker import run_legal_checker
from src.agents.moderator import classify_incoming_comment
from src.agents.penalizer import run_penalizer
from src.agents.researcher import run_researcher
from src.agents.state import EvidenceItem
from src.db.models import ProofArtifact, PublishedPost
from src.providers.llm_provider import deterministic_hash_embedding
from tests.conftest import make_fake_providers


def test_evidence_item_requires_proof():
    with pytest.raises(ValueError):
        EvidenceItem(claim_id="C1", statement="Unverified claim", source_url=None, proof_artifact_id=None)

    valid = EvidenceItem(
        claim_id="C1",
        statement="Verified claim",
        source_url="https://example.com/report",
    )
    assert valid.claim_id == "C1"


@pytest.mark.asyncio
async def test_researcher_drops_ungrounded_claims_and_uses_proof_artifacts(db_session, sample_tenant):
    art = ProofArtifact(
        tenant_id=sample_tenant.tenant_id,
        title="Internal Latency Log",
        artifact_type="benchmark_log",
        content_text="P99 latency dropped from 180ms to 45ms after HNSW tuning.",
        embedding=deterministic_hash_embedding("pgvector latency"),
    )
    db_session.add(art)
    await db_session.commit()

    llm_payload = json.dumps(
        {
            "claims": [
                {
                    "claim_id": "C1",
                    "statement": "Pgvector HNSW reduced p95 query latency by 42%.",
                    "source_url": "https://example.com/benchmark-2026",
                },
                {
                    "claim_id": "C2",
                    "statement": "Hallucinated stat with no URL or artifact",
                    "source_url": None,
                    "proof_artifact_id": None,
                },
            ]
        }
    )
    providers = make_fake_providers({"researcher": [llm_payload]})
    res = await run_researcher(
        {
            "tenant_id": str(sample_tenant.tenant_id),
            "raw_seed": "pgvector latency",
            "domain_profile": sample_tenant.domain_profile,
        },
        providers,
        db_session,
    )
    ledger = res["evidence_ledger"]
    assert len(ledger) == 1
    assert ledger[0]["claim_id"] == "C1"


@pytest.mark.asyncio
async def test_formatter_dedup_pivot_and_auto_targets(db_session, sample_tenant):
    seed = "Why pgvector beats standalone vector DBs for small teams"
    db_session.add(
        PublishedPost(
            tenant_id=sample_tenant.tenant_id,
            campaign_id=sample_tenant.tenant_id,
            platform="linkedin",
            format_type="post",
            idempotency_key="dedup-test-key",
            published_copy=seed,
            content_embedding=deterministic_hash_embedding(seed),
            published_at=datetime.now(UTC),
        )
    )
    await db_session.commit()

    providers = make_fake_providers(
        {
            "formatter": [
                json.dumps(
                    {
                        "thesis": "Contrarian take: when pgvector breaks down past 50M rows",
                        "angle_type": "contrarian",
                        "hook_variants": {"linkedin": ["Hook A", "Hook B"]},
                        "blueprints": {"linkedin": "Hook -> Proof -> CTA"},
                    }
                )
            ]
        }
    )
    out = await run_formatter(
        {
            "tenant_id": str(sample_tenant.tenant_id),
            "raw_seed": seed,
            "domain_profile": sample_tenant.domain_profile,
            "evidence_ledger": [{"claim_id": "C1", "statement": "Fact 1"}],
            "selected_targets": [],
        },
        providers,
        db_session,
    )
    assert out["selected_angle"]["pivoted"] is True
    assert len(out["selected_targets"]) >= 2


@pytest.mark.asyncio
async def test_creator_facebook_first_comment_and_x_limit(tmp_path):
    providers = make_fake_providers(
        {
            "creator": [
                json.dumps(
                    {
                        "body_copy": "Most engineers waste $500/mo on unused vector clusters. Read full notes at https://example.com/benchmark-2026",
                        "cited_claim_ids": ["C1"],
                    }
                ),
                json.dumps(
                    {
                        "body_copy": "A" * 350,
                        "cited_claim_ids": ["C1"],
                    }
                ),
            ]
        }
    )
    out = await run_creator(
        {
            "campaign_id": "camp-fb-x",
            "raw_seed": "Vector DB costs",
            "selected_targets": [
                {"platform": "facebook", "format_type": "page_post", "first_comment_link": True},
                {"platform": "x", "format_type": "single_post", "first_comment_link": False},
            ],
            "evidence_ledger": [
                {"claim_id": "C1", "statement": "42% lower latency", "source_url": "https://example.com/benchmark-2026"}
            ],
            "selected_angle": {"thesis": "Vector DB costs", "hook_variants": {}, "blueprints": {}},
            "style_dna": {"forbidden_phrases": []},
            "domain_profile": {"archetype": "solo_creator"},
        },
        providers,
    )
    fb = out["drafts"]["facebook:page_post"]
    assert "https://" not in fb["body_copy"]
    assert "https://example.com/benchmark-2026" in (fb["first_comment"] or "")

    x = out["drafts"]["x:single_post"]
    assert len(x["body_copy"]) <= 280


@pytest.mark.asyncio
async def test_triple_gates_auditor_legal_penalizer():
    providers = make_fake_providers(
        {"penalizer": [json.dumps({"low_info_gain": False})]}
    )

    # 1. Auditor catches missing citation
    audit_fail = await run_auditor(
        {
            "evidence_ledger": [{"claim_id": "C1", "statement": "Fact", "source_url": "https://ex.com", "verified": True}],
            "drafts": {"linkedin:post": {"body_copy": "Claim", "cited_claim_ids": ["C99"]}},
        },
        providers,
    )
    assert audit_fail["gate_reports"]["audit"]["passed"] is False

    # 2. Legal Checker blocks unverified IN finance prescriptive advice & appends ASCI #Ad
    legal_fail = await run_legal_checker(
        {
            "compliance_profile": {
                "jurisdiction": "IN",
                "regulated_vertical": "finance",
                "verified_credentials": {"is_verified": False},
            },
            "domain_profile": {"vertical": "finance"},
            "drafts": {
                "linkedin:post": {
                    "body_copy": "Strong buy now on XYZ stock for guaranteed return! Use promo code SAVE20.",
                    "cited_claim_ids": ["C1"],
                }
            },
        },
        providers,
    )
    assert legal_fail["gate_reports"]["legal"]["hard_blocked"] is True
    assert legal_fail["gate_reports"]["legal"]["passed"] is False
    assert "#Ad #Sponsored" in legal_fail["drafts"]["linkedin:post"]["body_copy"]

    # 3. Penalizer fails on forbidden phrase + FB body URL (< 8.0)
    pen_fail = await run_penalizer(
        {
            "style_dna": {"forbidden_phrases": ["game-changer"]},
            "drafts": {
                "facebook:page_post": {
                    "platform": "facebook",
                    "format_type": "page_post",
                    "body_copy": "This is a game-changer tool! Check https://example.com now.",
                }
            },
        },
        providers,
    )
    assert pen_fail["gate_reports"]["penalizer"]["score"] == 6.5
    assert pen_fail["gate_reports"]["penalizer"]["passed"] is False


@pytest.mark.asyncio
async def test_moderator_comment_classification():
    providers = make_fake_providers(
        {
            "moderator": [
                json.dumps({"category": "QUESTION", "suggested_reply": "Yes, works on PG16!"})
            ]
        }
    )
    spam = await classify_incoming_comment("Check my scam link https://spam.biz", providers)
    assert spam["category"] == "SPAM_TOXIC"
    assert spam["action"] == "AUTO_HIDE"

    q = await classify_incoming_comment("Does this support PostgreSQL 16?", providers)
    assert q["category"] == "QUESTION"
    assert q["action"] == "HITL_REPLY_QUEUE"


@pytest.mark.asyncio
async def test_langgraph_dag_with_bounded_retry(db_session, sample_tenant):
    providers = make_fake_providers(
        {
            "researcher": [
                json.dumps(
                    {
                        "claims": [
                            {
                                "claim_id": "C1",
                                "statement": "Pgvector HNSW reduced p95 latency by 42%.",
                                "source_url": "https://example.com/benchmark-2026",
                            }
                        ]
                    }
                )
            ],
            "formatter": [
                json.dumps(
                    {
                        "thesis": "Why pgvector HNSW cuts latency by 42%",
                        "angle_type": "teardown",
                        "hook_variants": {"linkedin": ["Most vector DBs add unnecessary infra.", "42% lower p95 latency with one index."]},
                        "blueprints": {"linkedin": "Hook -> Proof -> Takeaway"},
                    }
                )
            ],
            # First creator attempt has weak hook (-2.0) + forbidden phrase (-1.5) = 6.5 < 8.0 -> retry succeeds
            "creator": [
                json.dumps(
                    {
                        "body_copy": "Welcome to pgvector! This index is a total game-changer for latency (42% faster).",
                        "cited_claim_ids": ["C1"],
                    }
                ),
                json.dumps(
                    {
                        "body_copy": "Most teams spin up a separate vector DB too early.\n\nBenchmarking pgvector HNSW showed a 42% drop in p95 latency without extra cluster ops.",
                        "cited_claim_ids": ["C1"],
                    }
                ),
            ],
            "auditor": [
                json.dumps({"passed": True, "violations": []}),
                json.dumps({"passed": True, "violations": []}),
            ],
            "penalizer": [
                json.dumps({"low_info_gain": False}),
            ],
            "moderator": [
                json.dumps({"passed": True, "flagged_reasons": []}),
            ],
        }
    )

    graph = build_campaign_graph(providers, db_session)
    result = await graph.ainvoke(
        {
            "tenant_id": str(sample_tenant.tenant_id),
            "campaign_id": "camp-dag-1",
            "raw_seed": "pgvector HNSW benchmark",
            "quality_boost": False,
            "workspace_mode": "HITL_APPROVAL",
            "domain_profile": sample_tenant.domain_profile,
            "style_dna": sample_tenant.style_dna,
            "compliance_profile": sample_tenant.compliance_profile,
            "selected_targets": [{"platform": "linkedin", "format_type": "post"}],
            "retry_count": 0,
        },
        config={"configurable": {"thread_id": "camp-dag-1"}},
    )
    # HITL_APPROVAL pauses on a real LangGraph interrupt at the finalize node.
    assert "__interrupt__" in result
    snapshot = await graph.aget_state({"configurable": {"thread_id": "camp-dag-1"}})
    assert snapshot.values["retry_count"] == 1
    assert snapshot.values["gate_reports"]["penalizer"]["passed"] is True

    resumed = await graph.ainvoke(
        Command(resume="approve"),
        config={"configurable": {"thread_id": "camp-dag-1"}},
    )
    assert resumed["status"] == "APPROVED"
    assert resumed["hitl_approved"] is True


@pytest.mark.asyncio
async def test_selective_retry_regenerates_only_failed_platform(db_session, sample_tenant):
    providers = make_fake_providers(
        {
            "researcher": [
                json.dumps(
                    {
                        "claims": [
                            {
                                "claim_id": "C1",
                                "statement": "Pgvector HNSW reduced p95 latency by 42%.",
                                "source_url": "https://example.com/benchmark-2026",
                            }
                        ]
                    }
                )
            ],
            "formatter": [
                json.dumps(
                    {
                        "thesis": "Pgvector HNSW latency cut",
                        "angle_type": "teardown",
                        "hook_variants": {
                            "linkedin": ["Hook L1", "Hook L2"],
                            "facebook": ["Hook F1", "Hook F2"],
                        },
                        "blueprints": {"linkedin": "BP1", "facebook": "BP2"},
                    }
                )
            ],
            # Attempt 1: linkedin passes, facebook fails (weak hook + forbidden phrase -> -3.5)
            # Retry: creator should be called ONCE (only for facebook), keeping linkedin draft intact.
            "creator": [
                json.dumps(
                    {
                        "body_copy": "Benchmarking pgvector HNSW cut p95 latency by 42% in production.",
                        "cited_claim_ids": ["C1"],
                    }
                ),
                json.dumps(
                    {
                        "body_copy": "Welcome to our notes! This game-changer cut latency by 42%.",
                        "cited_claim_ids": ["C1"],
                    }
                ),
                json.dumps(
                    {
                        "body_copy": "How one Postgres index replaced an extra vector cluster and cut latency 42%.",
                        "cited_claim_ids": ["C1"],
                    }
                ),
            ],
            "auditor": [
                json.dumps({"passed": True, "violations": []}),
                json.dumps({"passed": True, "violations": []}),
            ],
            "penalizer": [
                json.dumps({"low_info_gain": False}),
            ],
            "moderator": [
                json.dumps({"passed": True, "flagged_reasons": []}),
            ],
        }
    )

    graph = build_campaign_graph(providers, db_session)
    await graph.ainvoke(
        {
            "tenant_id": str(sample_tenant.tenant_id),
            "campaign_id": "camp-selective-retry",
            "raw_seed": "pgvector HNSW benchmark",
            "quality_boost": False,
            "workspace_mode": "DRY_RUN",
            "domain_profile": sample_tenant.domain_profile,
            "style_dna": sample_tenant.style_dna,
            "compliance_profile": sample_tenant.compliance_profile,
            "selected_targets": [
                {"platform": "linkedin", "format_type": "post"},
                {"platform": "facebook", "format_type": "page_post", "first_comment_link": True},
            ],
            "retry_count": 0,
        },
        config={"configurable": {"thread_id": "camp-selective-retry"}},
    )
    snapshot = await graph.aget_state({"configurable": {"thread_id": "camp-selective-retry"}})
    assert snapshot.values["retry_count"] == 1
    assert providers.llm.calls.count("creator") == 3
    assert "Benchmarking pgvector HNSW" in snapshot.values["drafts"]["linkedin:post"]["body_copy"]
    assert "How one Postgres index" in snapshot.values["drafts"]["facebook:page_post"]["body_copy"]


@pytest.mark.asyncio
async def test_formatter_respects_weekly_cadence_quotas(db_session, sample_tenant):
    db_session.add(
        PublishedPost(
            tenant_id=sample_tenant.tenant_id,
            campaign_id=sample_tenant.tenant_id,
            platform="linkedin",
            format_type="post",
            idempotency_key="quota-li-1",
            published_copy="Recent LinkedIn post",
            published_at=datetime.now(UTC),
        )
    )
    await db_session.commit()

    providers = make_fake_providers(
        {
            "formatter": [
                json.dumps(
                    {
                        "thesis": "Quota-aware angle",
                        "angle_type": "analytical",
                        "hook_variants": {"x": ["H1", "H2"], "facebook": ["F1", "F2"]},
                        "blueprints": {"x": "BP", "facebook": "BP"},
                    }
                )
            ]
        }
    )
    domain_with_quota = {
        **sample_tenant.domain_profile,
        "platform_rules": {"weekly_quotas": {"linkedin": 1, "x": 5, "facebook": 5}},
    }
    out = await run_formatter(
        {
            "tenant_id": str(sample_tenant.tenant_id),
            "raw_seed": "Distinct fresh topic on SQLite WAL mode",
            "workspace_mode": "DRY_RUN",
            "domain_profile": domain_with_quota,
            "evidence_ledger": [{"claim_id": "C1", "statement": "Fact"}],
            "selected_targets": [],
        },
        providers,
        db_session,
    )
    selected_platforms = {t["platform"] for t in out["selected_targets"]}
    assert "linkedin" not in selected_platforms
    assert "x" in selected_platforms


@pytest.mark.asyncio
async def test_duckduckgo_adapter_runs_concurrent_nonblocking(monkeypatch):
    from src.providers import search_provider
    from src.providers.search_provider import DuckDuckGoAdapter, SearchResult

    monkeypatch.setattr(
        search_provider,
        "_ddgs_text_sync",
        lambda q, m: [SearchResult("DDG", "https://example.com/ddg", "snippet", "duckduckgo")],
    )
    monkeypatch.setattr(
        search_provider,
        "_parse_rss_sync",
        lambda u: [SearchResult("RSS", "https://example.com/rss", "rss body", "rss")],
    )

    async def fake_hn(q):
        return [SearchResult("HN", "https://news.ycombinator.com/item?id=1", "hn", "hackernews")]

    monkeypatch.setattr(search_provider, "_fetch_hn_results", fake_hn)

    results = await DuckDuckGoAdapter().search(
        "pgvector",
        max_results=5,
        rss_feeds=["https://example.com/feed.xml"],
    )
    assert {r.source_type for r in results} == {"duckduckgo", "rss", "hackernews"}


def test_parse_json_object_handles_fences_newlines_and_trailing_prose():
    from src.agents.json_utils import parse_json_object

    raw = (
        "```json\n"
        '{"body_copy": "Line 1\n\nLine 2", "cited_claim_ids": ["C1"]}\n'
        "```\n\n"
        "This rewritten post adheres to the guidelines."
    )
    parsed = parse_json_object(raw)
    assert parsed["body_copy"] == "Line 1\n\nLine 2"
    assert parsed["cited_claim_ids"] == ["C1"]


@pytest.mark.asyncio
async def test_creator_uploads_media_to_r2_storage(monkeypatch, tmp_path):
    from src.agents import creator

    uploaded_calls: list[tuple[str, str, str]] = []

    class FakeStorage:
        def upload_file(self, local_path, object_key, content_type):
            uploaded_calls.append((str(local_path), object_key, content_type))
            return f"https://cdn.example.com/{object_key}"

    monkeypatch.setattr(creator, "AssetStorage", FakeStorage)

    providers = make_fake_providers(
        {
            "creator": [
                json.dumps(
                    {
                        "body_copy": "Carousel breakdown of pgvector HNSW parameters.",
                        "cited_claim_ids": ["C1"],
                        "carousel_slides": ["Slide 1", "Slide 2"],
                    }
                )
            ]
        }
    )
    out = await run_creator(
        {
            "tenant_id": "t-r2",
            "campaign_id": "c-r2",
            "raw_seed": "pgvector carousel",
            "selected_targets": [{"platform": "linkedin", "format_type": "carousel"}],
            "evidence_ledger": [
                {"claim_id": "C1", "statement": "Fact", "source_url": "https://example.com"}
            ],
            "selected_angle": {"thesis": "pgvector carousel", "hook_variants": {}, "blueprints": {}},
            "style_dna": {"forbidden_phrases": []},
            "domain_profile": {"archetype": "solo_creator"},
        },
        providers,
    )
    asset = out["drafts"]["linkedin:carousel"]["media_assets"][0]
    assert asset["public_url"].startswith("https://cdn.example.com/tenants/t-r2/campaigns/c-r2/")
    assert len(uploaded_calls) == 1
    assert uploaded_calls[0][2] == "application/pdf"


@pytest.mark.asyncio
async def test_litellm_ollama_embedding_normalizes_to_1536_dims(monkeypatch):
    import litellm

    from src.core.config import ServiceTier, get_settings
    from src.core.finops import FinOpsTracker
    from src.providers.llm_provider import LiteLLMProvider

    settings = get_settings()
    monkeypatch.setattr(settings, "openai_api_key", "")
    monkeypatch.setattr(settings, "ollama_embedding_model", "ollama/nomic-embed-text")

    async def fake_aembedding(**kwargs):
        assert kwargs["model"] == "ollama/nomic-embed-text"
        return type("_Resp", (), {"data": [{"embedding": [3.0, 4.0] + [0.0] * 766}]})()

    monkeypatch.setattr(litellm, "aembedding", fake_aembedding)

    finops = FinOpsTracker.for_campaign(
        tenant_monthly_budget_usd=5.0,
        tenant_current_month_spend_usd=0.0,
    )
    provider = LiteLLMProvider(tier=ServiceTier.LEAN, finops=finops)
    vec = await provider.embed("pgvector HNSW")
    assert len(vec) == 1536
    assert abs(vec[0] - 0.6) < 1e-6
    assert abs(vec[1] - 0.8) < 1e-6


@pytest.mark.asyncio
async def test_litellm_emits_langfuse_trace_when_configured(monkeypatch):
    import sys
    import types

    import litellm

    from src.core.config import ServiceTier, get_settings
    from src.core.finops import FinOpsTracker
    from src.providers.llm_provider import LiteLLMProvider

    settings = get_settings()
    monkeypatch.setattr(settings, "langfuse_public_key", "pk-lf-test")
    monkeypatch.setattr(settings, "langfuse_secret_key", "sk-lf-test")
    monkeypatch.setattr(settings, "gemini_api_key", "gem-test")

    recorded: list[dict] = []

    class FakeTrace:
        def generation(self, **kwargs):
            recorded.append(kwargs)

    class FakeLangfuse:
        def __init__(self, **kwargs):
            pass

        def trace(self, **kwargs):
            return FakeTrace()

    fake_mod = types.ModuleType("langfuse")
    fake_mod.Langfuse = FakeLangfuse  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "langfuse", fake_mod)

    async def fake_acompletion(**kwargs):
        msg = type("_Msg", (), {"content": "ok"})()
        choice = type("_Choice", (), {"message": msg})()
        usage = type("_Usage", (), {"prompt_tokens": 10, "completion_tokens": 5})()
        return type("_Resp", (), {"choices": [choice], "usage": usage})()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    monkeypatch.setattr(litellm, "completion_cost", lambda **kwargs: 0.002)

    finops = FinOpsTracker.for_campaign(
        tenant_monthly_budget_usd=5.0,
        tenant_current_month_spend_usd=0.0,
    )
    provider = LiteLLMProvider(tier=ServiceTier.LEAN, finops=finops)
    res = await provider.generate("researcher", "sys", "usr")
    assert res.content == "ok"
    assert len(recorded) == 1
    assert recorded[0]["usage"] == {"input": 10, "output": 5}


@pytest.mark.asyncio
async def test_ffmpeg_adapter_generates_srt_captions_fallback(tmp_path):
    from src.providers.video_provider import FFmpegLocalAdapter

    audio = tmp_path / "voiceover.mp3"
    audio.write_bytes(b"fake-mp3")
    srt = tmp_path / "captions.srt"

    adapter = FFmpegLocalAdapter()
    result = await adapter._generate_srt_captions(
        audio, srt, "Pgvector HNSW cuts latency by 42 percent. Tuning m=16 keeps recall high."
    )
    assert result == srt
    text = srt.read_text(encoding="utf-8")
    assert "00:00:00,000 -->" in text
    assert "Pgvector HNSW cuts latency" in text


@pytest.mark.asyncio
async def test_researcher_rejects_unretrieved_urls_and_unrelated_artifacts(db_session, sample_tenant):
    from src.db.vector_store import search_proof_artifacts
    from src.providers.search_provider import SearchResult

    # Unrelated artifact should not be returned for an unrelated seed
    unrelated = ProofArtifact(
        tenant_id=sample_tenant.tenant_id,
        title="HNSW Tuning Parameters",
        artifact_type="benchmark_log",
        source_uri="https://example.com/hnsw-tuning",
        content_text="HNSW m=16 ef_construction=64",
        embedding=deterministic_hash_embedding("HNSW tuning pgvector"),
    )
    db_session.add(unrelated)
    await db_session.commit()

    relevant_hits = await search_proof_artifacts(
        db_session,
        sample_tenant.tenant_id,
        query_embedding=deterministic_hash_embedding("RBI banking regulations India"),
        query_text="RBI banking regulations India",
    )
    assert relevant_hits == []

    # LLM cites a hallucinated URL not present in search_results -> rejected
    providers = make_fake_providers(
        {
            "researcher": [
                json.dumps(
                    {
                        "claims": [
                            {
                                "claim_id": "C1",
                                "statement": "Hallucinated source claim",
                                "source_url": "https://example.com/hallucinated-url",
                            }
                        ]
                    }
                )
            ]
        },
        search_results=[
            SearchResult(
                title="Official RBI Page",
                url="https://www.rbi.org.in/scripts/banklinks.aspx",
                snippet="Scheduled commercial banks list.",
                source_type="duckduckgo",
            )
        ],
    )
    res = await run_researcher(
        {
            "tenant_id": str(sample_tenant.tenant_id),
            "raw_seed": "RBI banking regulations India",
            "domain_profile": sample_tenant.domain_profile,
        },
        providers,
        db_session,
    )
    # Hallucinated example.com claim dropped; deterministic fallback uses real search URL
    assert len(res["evidence_ledger"]) == 1
    assert res["evidence_ledger"][0]["source_url"] == "https://www.rbi.org.in/scripts/banklinks.aspx"
