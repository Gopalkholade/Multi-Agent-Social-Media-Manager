"""Researcher Agent: Builds a verified EvidenceLedger from external search & tenant proof artifacts."""
from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.agents.json_utils import parse_json_object
from src.agents.state import CampaignState, EvidenceItem
from src.db.models import ProofArtifact
from src.db.vector_store import search_proof_artifacts
from src.providers.registry import ProviderBundle


async def run_researcher(
    state: CampaignState,
    providers: ProviderBundle,
    session: AsyncSession,
) -> dict[str, Any]:
    """Query configured SearchProvider + tenant pgvector proof_artifacts into EvidenceLedger."""
    raw_seed = state["raw_seed"]
    tenant_id = UUID(state["tenant_id"])
    domain_profile = state.get("domain_profile", {})
    rss_feeds = domain_profile.get("rss_feeds", [])
    attached_ids_raw = list(state.get("attached_artifact_ids") or [])
    attached_uuids: list[UUID] = []
    for raw_id in attached_ids_raw:
        try:
            attached_uuids.append(UUID(str(raw_id)))
        except ValueError:
            continue

    attached_artifacts: list[ProofArtifact] = []
    if attached_uuids:
        res_attached = await session.execute(
            select(ProofArtifact).where(
                ProofArtifact.tenant_id == tenant_id,
                ProofArtifact.artifact_id.in_(attached_uuids),
            )
        )
        attached_artifacts = list(res_attached.scalars().all())

    # 1. Run external search + seed embedding concurrently, then query tenant proof_artifacts
    search_results, seed_embedding = await asyncio.gather(
        providers.search.search(raw_seed, max_results=8, rss_feeds=rss_feeds),
        providers.llm.embed(raw_seed),
    )
    retrieved_artifacts = await search_proof_artifacts(
        session=session,
        tenant_id=tenant_id,
        query_embedding=seed_embedding,
        query_text=raw_seed,
        limit=5,
    )

    seen_art_ids: set[UUID] = set()
    proof_artifacts: list[ProofArtifact] = []
    attached_id_set: set[UUID] = {art.artifact_id for art in attached_artifacts}
    for art in [*attached_artifacts, *retrieved_artifacts]:
        if art.artifact_id not in seen_art_ids:
            seen_art_ids.add(art.artifact_id)
            proof_artifacts.append(art)

    source_context_lines: list[str] = []
    for idx, res in enumerate(search_results, start=1):
        source_context_lines.append(
            f"[WEB-{idx}] title={res.title} | url={res.url} | snippet={res.snippet[:400]}"
        )
    for art in proof_artifacts:
        excerpt_limit = 2500 if art.artifact_id in attached_id_set else 400
        source_context_lines.append(
            f"[ARTIFACT-{art.artifact_id}] title={art.title} | uri={art.source_uri or ''} | text={art.content_text[:excerpt_limit]}"
        )

    allowed_urls = {res.url for res in search_results if res.url} | {
        art.source_uri
        for art in proof_artifacts
        if art.source_uri and art.source_uri.startswith("http")
    }
    allowed_artifact_ids = {str(art.artifact_id) for art in proof_artifacts}

    system_prompt = (
        "You are the Researcher Agent. Extract atomic, verifiable factual claims from ONLY the provided sources. "
        "Every claim MUST copy an exact HTTP `source_url` verbatim from [WEB-*] or [ARTIFACT-*] above, "
        "OR set `proof_artifact_id` to an exact ARTIFACT UUID above. "
        "NEVER invent statistics, guess URLs, or use placeholder domains like example.com. Return JSON: "
        '{"claims": [{"claim_id": "C1", "statement": "...", "source_url": "<exact URL from sources or null>", "proof_artifact_id": null, "source_type": "web"}]}'
    )
    user_prompt = (
        f"Topic seed: {raw_seed}\n"
        f"Vertical: {domain_profile.get('vertical', 'general')}\n\n"
        f"Available verified sources:\n" + ("\n".join(source_context_lines) or "(none)")
    )

    response = await providers.llm.generate(
        "researcher",
        system_prompt,
        user_prompt,
        temperature=0.1,
    )
    parsed = parse_json_object(response.content)
    raw_claims = parsed.get("claims", [])

    verified_ledger: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_claims, start=1):
        if not isinstance(item, dict):
            continue
        raw_url = str(item.get("source_url") or "").strip() or None
        if raw_url not in allowed_urls:
            raw_url = None

        raw_artifact_id = str(item.get("proof_artifact_id") or "").strip() or None
        if raw_artifact_id not in allowed_artifact_ids:
            raw_artifact_id = None

        source_type = item.get("source_type")
        if raw_artifact_id and not raw_url:
            source_type = "proof_artifact"
        elif source_type not in ("web", "rss", "hackernews", "reddit", "proof_artifact"):
            source_type = "web"

        candidate = {
            "claim_id": item.get("claim_id") or f"C{idx}",
            "statement": str(item.get("statement", "")).strip(),
            "source_url": raw_url,
            "proof_artifact_id": raw_artifact_id,
            "source_type": source_type,
            "verified": True,
        }
        if not candidate["statement"]:
            continue
        try:
            validated = EvidenceItem.model_validate(candidate)
            verified_ledger.append(validated.model_dump())
        except Exception:
            # Zero-Proof = Zero-Claim Rule: discard claims without proof
            continue

    # Deterministic fallback if LLM returned no structured JSON but sources exist
    if not verified_ledger:
        counter = 1
        for art in attached_artifacts:
            try:
                ev = EvidenceItem(
                    claim_id=f"C{counter}",
                    statement=f"{art.title}: {art.content_text[:400]}".strip(": "),
                    proof_artifact_id=str(art.artifact_id),
                    source_url=art.source_uri if (art.source_uri or "").startswith("http") else None,
                    source_type="proof_artifact",
                    verified=True,
                )
                verified_ledger.append(ev.model_dump())
                counter += 1
            except Exception:
                continue
        for res in search_results[:4]:
            if res.snippet:
                try:
                    ev = EvidenceItem(
                        claim_id=f"C{counter}",
                        statement=f"{res.title}: {res.snippet[:240]}".strip(": "),
                        source_url=res.url,
                        source_type=res.source_type,
                        verified=True,
                    )
                    verified_ledger.append(ev.model_dump())
                    counter += 1
                except Exception:
                    continue
        for art in [a for a in proof_artifacts if a.artifact_id not in attached_id_set][:3]:
            try:
                ev = EvidenceItem(
                    claim_id=f"C{counter}",
                    statement=f"{art.title}: {art.content_text[:240]}".strip(": "),
                    proof_artifact_id=str(art.artifact_id),
                    source_url=art.source_uri if (art.source_uri or "").startswith("http") else None,
                    source_type="proof_artifact",
                    verified=True,
                )
                verified_ledger.append(ev.model_dump())
                counter += 1
            except Exception:
                continue

    return {
        "evidence_ledger": verified_ledger,
        "usd_spent": providers.finops.campaign_usd_spent,
        "billing_source": providers.finops.billing_source.value,
    }
