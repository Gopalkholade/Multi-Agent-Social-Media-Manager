export type ServiceTier = "LEAN" | "PRO" | "STUDIO";
export type WorkspaceMode = "DRY_RUN" | "HITL_APPROVAL" | "AUTO_PILOT";
export type PlatformName = "linkedin" | "x" | "facebook";
export type FormatType =
  | "post"
  | "article"
  | "carousel"
  | "single_post"
  | "thread"
  | "page_post"
  | "multi_photo"
  | "reel";

export interface PlatformTarget {
  platform: PlatformName;
  format_type: FormatType;
  first_comment_link?: boolean;
}

export interface Tenant {
  tenant_id: string;
  name: string;
  service_tier: ServiceTier;
  workspace_mode: WorkspaceMode;
  tier_config: Record<string, unknown>;
  configured_byok_providers: string[];
  domain_profile: Record<string, unknown>;
  style_dna: Record<string, unknown>;
  compliance_profile: Record<string, unknown>;
  monthly_budget_usd: number;
  current_month_spend_usd: number;
  telegram_chat_id: string | null;
  telegram_allowed_user_ids: string[];
}

export interface EvidenceItem {
  claim_id: string;
  statement: string;
  source_url: string | null;
  proof_artifact_id: string | null;
  source_type: string;
  verified: boolean;
}

export interface SelectedAngle {
  thesis: string;
  angle_type: string;
  pivoted: boolean;
  pivot_reason: string | null;
  max_similarity_60d: number;
  hook_variants: Record<string, string[]>;
  blueprints: Record<string, string>;
}

export interface PlatformDraft {
  platform: PlatformName;
  format_type: FormatType;
  hook_variants: string[];
  body_copy: string;
  first_comment: string | null;
  thread_items: string[];
  hashtags?: string[];
  media_assets: Array<Record<string, unknown>>;
  cited_claim_ids: string[];
}

export interface GateReports {
  preflight?: { passed: boolean; missing_oauth_platforms?: string[] };
  audit?: { passed: boolean; zero_proof_violations?: string[]; feedback?: string };
  legal?: {
    passed: boolean;
    hard_blocked?: boolean;
    disclaimers_added?: string[];
    ad_disclosure_added?: boolean;
    license_appended?: string | null;
    violations?: string[];
    feedback?: string;
  };
  penalizer?: {
    score: number;
    passed: boolean;
    deductions?: Array<{ platform: string; reason: string; points: number }>;
    feedback?: string;
  };
  moderator?: { passed: boolean; flagged_reasons?: string[]; feedback?: string };
  publish?: {
    passed: boolean;
    dry_run?: boolean;
    errors?: string[];
    results?: Array<Record<string, unknown>>;
  };
}

export interface Campaign {
  campaign_id: string;
  tenant_id: string;
  raw_seed: string;
  quality_boost: boolean;
  selected_targets: PlatformTarget[];
  attached_artifact_ids?: string[];
  evidence_ledger: EvidenceItem[];
  selected_angle: SelectedAngle | null;
  drafts: Record<string, PlatformDraft>;
  gate_reports: GateReports;
  usd_spent: number;
  billing_source: string;
  retry_count: number;
  status: string;
  failure_reason?: string | null;
  scheduled_at: string | null;
  confirmation_message?: string | null;
}

export interface OAuthAccount {
  id: string;
  platform: string;
  platform_account_id: string;
  status: string;
  expires_at: string | null;
}

export interface ProofArtifact {
  artifact_id: string;
  title: string;
  artifact_type: string;
  source_uri: string | null;
  content_text: string;
  created_at: string;
}

export interface PublishedPostAnalytics {
  post_id: string;
  campaign_id: string;
  platform: string;
  format_type: string;
  external_post_id: string | null;
  post_url?: string | null;
  published_copy: string;
  metrics_24h: Record<string, number> | null;
  metrics_72h: Record<string, number> | null;
  is_outlier_winner: boolean;
}

export interface TenantAnalytics {
  tenant_id: string;
  published_posts: PublishedPostAnalytics[];
  outlier_winner_ids: string[];
}

export interface ReplyQueueItem {
  reply_id: string;
  tenant_id: string;
  platform: string;
  comment_id: string;
  comment_url?: string | null;
  comment_text: string;
  suggested_reply: string | null;
  status: string;
  external_reply_id: string | null;
}

export interface TrendSuggestion {
  title: string;
  url: string;
  source_type: string;
  summary: string;
  suggested_seed: string;
  discovered_at: string;
}

export interface PostAnalysisItem {
  post_id: string;
  campaign_id: string;
  platform: string;
  format_type: string;
  angle_type: string | null;
  has_visual: boolean;
  performance_tier: "OUTLIER_WINNER" | "ABOVE_AVERAGE" | "UNDERPERFORMING" | "NO_METRICS";
  weighted_engagement_rate: number;
  metrics: Record<string, number> | null;
  formatting: {
    word_count: number;
    char_count: number;
    paragraph_count: number;
    hook_length: number;
    hashtag_count: number;
    emoji_count: number;
    has_question_cta: boolean;
    has_indented_bullets: boolean;
  };
  diagnoses: string[];
}

export interface StrategyEvaluationReport {
  tenant_id: string;
  total_posts: number;
  synced_posts: number;
  outlier_count: number;
  underperforming_count: number;
  post_analyses: PostAnalysisItem[];
  adjusted_strategy: {
    updated_at: string;
    baseline_weighted_rate: number;
    visual_lift_multiplier: number;
    top_performing_formats: string[];
    ranked_formats: Array<{ format_key: string; avg_weighted_rate: number; count: number }>;
    recommended_hashtags: Record<string, string>;
    formatter_guidance: string;
    creator_guidance: string;
    summary: string;
  };
}
