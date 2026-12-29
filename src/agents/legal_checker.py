"""Legal Affairs Checker: Indian SEBI/ASCI/NMC/CCPA rules & credential gates."""
from __future__ import annotations

import re
from typing import Any

from src.agents.state import CampaignState, LegalReport
from src.providers.registry import ProviderBundle

REGULATED_VERTICALS = {"finance", "healthcare", "legal"}

FINANCE_PRESCRIPTIVE_RE = re.compile(
    r"\b(buy now|sell now|strong buy|target price|guaranteed return|multibagger|100% return|must buy)\b",
    re.IGNORECASE,
)
HEALTHCARE_PRESCRIPTIVE_RE = re.compile(
    r"\b(take \d+\s?mg|dosage|cures? cancer|guaranteed cure|stop taking your medication)\b",
    re.IGNORECASE,
)
PROMO_RE = re.compile(
    r"\b(affiliate|promo code|use code|sponsored|partnered with|discount link)\b",
    re.IGNORECASE,
)

STATUTORY_DISCLAIMERS = {
    "finance": "Disclaimer: For educational purposes only. Not SEBI-registered investment advice; consult a qualified financial advisor.",
    "healthcare": "Disclaimer: Informational only, not medical advice. Consult a licensed physician before making health decisions.",
    "legal": "Disclaimer: General legal information only; does not constitute formal legal counsel.",
}


async def run_legal_checker(
    state: CampaignState,
    providers: ProviderBundle,
) -> dict[str, Any]:
    """Enforce Indian jurisdiction gates, credential footers, and ASCI disclosures."""
    compliance = state.get("compliance_profile", {})
    domain = state.get("domain_profile", {})
    drafts = dict(state.get("drafts") or {})
    gate_reports = dict(state.get("gate_reports") or {})

    jurisdiction = str(compliance.get("jurisdiction", "IN")).upper()
    regulated_vertical = str(
        compliance.get("regulated_vertical") or domain.get("vertical") or ""
    ).lower()
    creds = compliance.get("verified_credentials", {}) or {}
    is_verified = bool(creds.get("is_verified", False))
    license_number = (
        creds.get("license_number")
        or creds.get("sebi_reg_no")
        or creds.get("nmc_reg_no")
        or creds.get("icai_no")
    )

    violations: list[str] = []
    failed_keys: list[str] = []
    disclaimers_added: list[str] = []
    ad_disclosure_added = False
    hard_blocked = False

    updated_drafts: dict[str, dict[str, Any]] = {}
    for key, raw_draft in drafts.items():
        draft = dict(raw_draft)
        body = str(draft.get("body_copy", ""))

        # Indian Regulatory & Credential Gate
        if jurisdiction == "IN" and regulated_vertical in REGULATED_VERTICALS:
            if not is_verified:
                if regulated_vertical == "finance" and FINANCE_PRESCRIPTIVE_RE.search(body):
                    hard_blocked = True
                    failed_keys.append(key)
                    violations.append(
                        f"HARD_BLOCKED ({key}): Unverified tenant cannot publish prescriptive finance buy/sell or guaranteed return claims."
                    )
                if regulated_vertical == "healthcare" and HEALTHCARE_PRESCRIPTIVE_RE.search(body):
                    hard_blocked = True
                    failed_keys.append(key)
                    violations.append(
                        f"HARD_BLOCKED ({key}): Unverified tenant cannot publish medical dosage or cure claims."
                    )

                disclaimer = STATUTORY_DISCLAIMERS[regulated_vertical]
                if disclaimer not in body:
                    body = f"{body}\n\n{disclaimer}".strip()
                    disclaimers_added.append(disclaimer)
            elif license_number:
                footer = f"Verified Registration: {license_number}"
                if str(license_number) not in body:
                    body = f"{body}\n\n{footer}".strip()

        # ASCI promotional / affiliate disclosure
        if PROMO_RE.search(body) and "#Ad" not in body and "#Sponsored" not in body:
            body = f"{body}\n\n#Ad #Sponsored".strip()
            ad_disclosure_added = True

        draft["body_copy"] = body
        updated_drafts[key] = draft

    passed = not hard_blocked and len(violations) == 0
    feedback = (
        "Compliance checks passed."
        if passed
        else "Rewrite to strictly educational framing without prescriptive claims: " + "; ".join(violations)
    )

    report = LegalReport(
        passed=passed,
        hard_blocked=hard_blocked,
        disclaimers_added=list(dict.fromkeys(disclaimers_added)),
        ad_disclosure_added=ad_disclosure_added,
        license_appended=str(license_number) if (is_verified and license_number) else None,
        violations=violations,
        failed_keys=list(dict.fromkeys(failed_keys)),
        feedback=feedback,
    )
    gate_reports["legal"] = report.model_dump()

    return {
        "drafts": updated_drafts,
        "gate_reports": gate_reports,
        "usd_spent": providers.finops.campaign_usd_spent,
    }
