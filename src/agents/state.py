"""Pydantic schemas and LangGraph CampaignState definition."""
from __future__ import annotations

from typing import Any, Literal, TypedDict

from pydantic import BaseModel, Field, model_validator

PlatformName = Literal["linkedin", "x", "facebook"]
FormatType = Literal[
    "post",
    "article",
    "carousel",
    "single_post",
    "thread",
    "page_post",
    "multi_photo",
    "reel",
]


class PlatformTarget(BaseModel):
    platform: PlatformName
    format_type: FormatType
    first_comment_link: bool = True


class EvidenceItem(BaseModel):
    claim_id: str
    statement: str
    source_url: str | None = None
    proof_artifact_id: str | None = None
    source_type: str = "web"
    verified: bool = True

    @model_validator(mode="after")
    def require_source_or_artifact(self) -> EvidenceItem:
        has_http = bool(
            self.source_url
            and (self.source_url.startswith("http://") or self.source_url.startswith("https://"))
        )
        has_artifact = bool(self.proof_artifact_id)
        if not (has_http or has_artifact):
            raise ValueError(
                "Zero-Proof violation: EvidenceItem requires a valid HTTP source_url or proof_artifact_id."
            )
        return self


class SelectedAngle(BaseModel):
    thesis: str
    angle_type: str = "analytical"
    pivoted: bool = False
    pivot_reason: str | None = None
    max_similarity_60d: float = 0.0
    hook_variants: dict[str, list[str]] = Field(default_factory=dict)
    blueprints: dict[str, str] = Field(default_factory=dict)


class PlatformDraft(BaseModel):
    platform: PlatformName
    format_type: FormatType
    hook_variants: list[str] = Field(default_factory=list)
    body_copy: str
    first_comment: str | None = None
    thread_items: list[str] = Field(default_factory=list)
    hashtags: list[str] = Field(default_factory=list)
    media_assets: list[dict[str, Any]] = Field(default_factory=list)
    cited_claim_ids: list[str] = Field(default_factory=list)


class AuditReport(BaseModel):
    passed: bool
    zero_proof_violations: list[str] = Field(default_factory=list)
    failed_keys: list[str] = Field(default_factory=list)
    feedback: str = ""


class LegalReport(BaseModel):
    passed: bool
    hard_blocked: bool = False
    disclaimers_added: list[str] = Field(default_factory=list)
    ad_disclosure_added: bool = False
    license_appended: str | None = None
    violations: list[str] = Field(default_factory=list)
    failed_keys: list[str] = Field(default_factory=list)
    feedback: str = ""


class PenalizerDeduction(BaseModel):
    platform: str
    reason: str
    points: float


class PenalizerReport(BaseModel):
    score: float
    passed: bool
    deductions: list[PenalizerDeduction] = Field(default_factory=list)
    feedback: str = ""


class ModeratorReport(BaseModel):
    passed: bool
    flagged_reasons: list[str] = Field(default_factory=list)


class CampaignState(TypedDict, total=False):
    tenant_id: str
    campaign_id: str
    raw_seed: str
    quality_boost: bool
    workspace_mode: str
    domain_profile: dict[str, Any]
    style_dna: dict[str, Any]
    compliance_profile: dict[str, Any]
    selected_targets: list[dict[str, Any]]
    attached_artifact_ids: list[str]
    evidence_ledger: list[dict[str, Any]]
    selected_angle: dict[str, Any]
    drafts: dict[str, dict[str, Any]]
    gate_reports: dict[str, Any]
    rewrite_instructions: str
    failed_draft_keys: list[str]
    available_platforms: list[str]
    retry_count: int
    usd_spent: float
    billing_source: str
    status: str
    hitl_approved: bool | None
    hitl_decision: str | None
    error: str | None
