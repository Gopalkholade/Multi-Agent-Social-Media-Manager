"""Auditor Agent: Proof-to-claim verification gate enforcing Zero-Proof = Zero-Claim."""
from __future__ import annotations

from typing import Any

from src.agents.json_utils import parse_json_object
from src.agents.state import AuditReport, CampaignState
from src.providers.registry import ProviderBundle


async def run_auditor(
    state: CampaignState,
    providers: ProviderBundle,
) -> dict[str, Any]:
    """Verify every draft's claims map to verified=True entries in evidence_ledger."""
    evidence_ledger = state.get("evidence_ledger", [])
    drafts = state.get("drafts", {})
    gate_reports = dict(state.get("gate_reports") or {})

    verified_ids = {
        item["claim_id"]
        for item in evidence_ledger
        if item.get("verified") is True
        and (
            (item.get("source_url") or "").startswith("http")
            or bool(item.get("proof_artifact_id"))
        )
    }

    zero_proof_violations: list[str] = []
    failed_keys: list[str] = []
    if not verified_ids:
        zero_proof_violations.append("ZERO_PROOF_VIOLATION: EvidenceLedger has zero verified claims.")
        failed_keys.extend(drafts.keys())

    for key, draft in drafts.items():
        cited = draft.get("cited_claim_ids", [])
        if not cited:
            zero_proof_violations.append(
                f"ZERO_PROOF_VIOLATION: Draft '{key}' has no cited_claim_ids."
            )
            failed_keys.append(key)
            continue
        unknown = [cid for cid in cited if cid not in verified_ids]
        if unknown:
            zero_proof_violations.append(
                f"ZERO_PROOF_VIOLATION: Draft '{key}' references unverified claim IDs: {unknown}"
            )
            failed_keys.append(key)

    # LLM cross-check for invented numbers/statistics not in evidence_ledger
    if drafts and evidence_ledger and not zero_proof_violations:
        system_prompt = (
            "You are the Auditor Agent. Check if the drafts introduce ANY factual statistics, quotes, "
            "or empirical claims not backed by the EvidenceLedger. "
            'Return JSON: {"passed": true|false, "violations": ["..."], "feedback": "..."}'
        )
        user_prompt = (
            f"EvidenceLedger: {evidence_ledger}\n\n"
            f"Drafts: {drafts}"
        )
        response = await providers.llm.generate("auditor", system_prompt, user_prompt, temperature=0.0)
        parsed = parse_json_object(response.content)
        if parsed and parsed.get("passed") is False:
            for v in parsed.get("violations", ["Unsupported factual claim detected."]):
                zero_proof_violations.append(f"ZERO_PROOF_VIOLATION: {v}")
            for key in drafts:
                if any(key in str(v) for v in parsed.get("violations", [])):
                    failed_keys.append(key)

    passed = len(zero_proof_violations) == 0
    feedback = (
        "All claims verified against EvidenceLedger."
        if passed
        else "Remove or ground unsupported claims: " + "; ".join(zero_proof_violations)
    )
    report = AuditReport(
        passed=passed,
        zero_proof_violations=zero_proof_violations,
        failed_keys=list(dict.fromkeys(failed_keys)),
        feedback=feedback,
    )
    gate_reports["audit"] = report.model_dump()

    return {
        "gate_reports": gate_reports,
        "usd_spent": providers.finops.campaign_usd_spent,
    }
