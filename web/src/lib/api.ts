import type {
  Campaign,
  OAuthAccount,
  PlatformDraft,
  PlatformTarget,
  ProofArtifact,
  ReplyQueueItem,
  ServiceTier,
  StrategyEvaluationReport,
  Tenant,
  TenantAnalytics,
  TrendSuggestion,
  WorkspaceMode,
} from "./types";

const BASE = "/api/backend";

async function request<T>(path: string, init: RequestInit = {}, apiKey?: string): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body && !(init.body instanceof FormData) && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (apiKey) {
    headers.set("X-API-Key", apiKey);
  }
  const resp = await fetch(`${BASE}${path}`, { ...init, headers, cache: "no-store" });
  if (!resp.ok) {
    let detail = resp.statusText;
    try {
      const errBody = await resp.json();
      detail = errBody?.detail || JSON.stringify(errBody);
    } catch {
      // ignore non-json error bodies
    }
    throw new Error(`${resp.status}: ${detail}`);
  }
  return resp.json() as Promise<T>;
}

export const api = {
  health: () => request<{ status: string }>("/health"),

  listTenants: (apiKey?: string) => request<Tenant[]>("/tenants", {}, apiKey),

  createTenant: (payload: Record<string, unknown>, apiKey?: string) =>
    request<Tenant>("/tenants", { method: "POST", body: JSON.stringify(payload) }, apiKey),

  updateTenantTier: (
    tenantId: string,
    payload: {
      service_tier?: ServiceTier;
      workspace_mode?: WorkspaceMode;
      tier_config?: Record<string, unknown>;
      monthly_budget_usd?: number;
      telegram_chat_id?: string | null;
      telegram_allowed_user_ids?: string[];
    },
    apiKey?: string
  ) =>
    request<Tenant>(
      `/tenants/${tenantId}/tier`,
      { method: "PATCH", body: JSON.stringify(payload) },
      apiKey
    ),

  upsertByokKeys: (tenantId: string, keys: Record<string, string>, apiKey?: string) =>
    request<Tenant>(
      `/tenants/${tenantId}/byok`,
      { method: "PUT", body: JSON.stringify({ keys }) },
      apiKey
    ),

  listOAuth: (tenantId: string, apiKey?: string) =>
    request<OAuthAccount[]>(`/tenants/${tenantId}/oauth`, {}, apiKey),

  upsertOAuth: (
    tenantId: string,
    payload: {
      platform: string;
      platform_account_id: string;
      access_token: string;
      refresh_token?: string;
      expires_at?: string;
    },
    apiKey?: string
  ) =>
    request<OAuthAccount>(
      `/tenants/${tenantId}/oauth`,
      { method: "POST", body: JSON.stringify(payload) },
      apiKey
    ),

  listProofArtifacts: (tenantId: string, apiKey?: string) =>
    request<ProofArtifact[]>(`/tenants/${tenantId}/proof-artifacts`, {}, apiKey),

  createProofArtifact: (
    tenantId: string,
    payload: {
      title: string;
      artifact_type: string;
      source_uri?: string;
      content_text: string;
    },
    apiKey?: string
  ) =>
    request<{ artifact_id: string; title: string }>(
      `/tenants/${tenantId}/proof-artifacts`,
      { method: "POST", body: JSON.stringify(payload) },
      apiKey
    ),

  uploadProofArtifact: (
    tenantId: string,
    file: File,
    options?: {
      title?: string;
      artifact_type?: string;
      source_uri?: string;
    },
    apiKey?: string
  ) => {
    const form = new FormData();
    form.append("file", file);
    if (options?.title) form.append("title", options.title);
    form.append("artifact_type", options?.artifact_type || "document");
    if (options?.source_uri) form.append("source_uri", options.source_uri);
    return request<{
      artifact_id: string;
      title: string;
      artifact_type: string;
      source_uri: string | null;
      content_text: string;
      char_count: number;
      created_at: string;
    }>(
      `/tenants/${tenantId}/proof-artifacts/upload`,
      { method: "POST", body: form },
      apiKey
    );
  },

  deleteProofArtifact: (tenantId: string, artifactId: string, apiKey?: string) =>
    request<{ deleted: boolean; artifact_id: string }>(
      `/tenants/${tenantId}/proof-artifacts/${artifactId}`,
      { method: "DELETE" },
      apiKey
    ),

  listCampaigns: (tenantId: string, apiKey?: string) =>
    request<{ tenant_id: string; campaigns: Campaign[] }>(
      `/tenants/${tenantId}/campaigns`,
      {},
      apiKey
    ),

  createCampaign: (
    payload: {
      tenant_id: string;
      raw_seed: string;
      quality_boost: boolean;
      selected_targets: PlatformTarget[];
      attached_artifact_ids?: string[];
      run_immediately: boolean;
      scheduled_at?: string | null;
      auto_schedule_best_time?: boolean;
      stagger_minutes?: number;
    },
    apiKey?: string
  ) =>
    request<Campaign>("/campaigns", { method: "POST", body: JSON.stringify(payload) }, apiKey),

  hitlDecision: (
    campaignId: string,
    action: "approve" | "reject",
    editedDrafts?: Record<string, PlatformDraft>,
    apiKey?: string
  ) =>
    request<Campaign>(
      `/campaigns/${campaignId}/hitl`,
      {
        method: "POST",
        body: JSON.stringify({
          action,
          edited_drafts: editedDrafts ?? null,
        }),
      },
      apiKey
    ),

  retryCampaign: (
    campaignId: string,
    mode: "auto" | "publish" | "full" = "auto",
    runImmediately = false,
    apiKey?: string
  ) =>
    request<Campaign>(
      `/campaigns/${campaignId}/retry`,
      {
        method: "POST",
        body: JSON.stringify({ mode, run_immediately: runImmediately }),
      },
      apiKey
    ),

  deleteCampaign: (campaignId: string, apiKey?: string) =>
    request<{ deleted_ids: string[]; deleted_count: number }>(
      `/campaigns/${campaignId}`,
      { method: "DELETE" },
      apiKey
    ),

  bulkDeleteCampaigns: (campaignIds: string[], apiKey?: string) =>
    request<{ deleted_ids: string[]; deleted_count: number }>(
      `/campaigns/bulk-delete`,
      { method: "POST", body: JSON.stringify({ campaign_ids: campaignIds }) },
      apiKey
    ),

  getAnalytics: (tenantId: string, apiKey?: string) =>
    request<TenantAnalytics>(`/tenants/${tenantId}/analytics`, {}, apiKey),

  listReplyQueue: (tenantId: string, apiKey?: string) =>
    request<ReplyQueueItem[]>(`/tenants/${tenantId}/reply-queue`, {}, apiKey),

  approveReply: (replyId: string, replyText: string | null, apiKey?: string) =>
    request<ReplyQueueItem>(
      `/replies/${replyId}/approve`,
      { method: "POST", body: JSON.stringify({ reply_text: replyText }) },
      apiKey
    ),

  getStrategy: (tenantId: string, apiKey?: string) =>
    request<StrategyEvaluationReport>(`/tenants/${tenantId}/strategy`, {}, apiKey),

  evaluateStrategy: (tenantId: string, apiKey?: string) =>
    request<StrategyEvaluationReport>(
      `/tenants/${tenantId}/strategy/evaluate`,
      { method: "POST" },
      apiKey
    ),

  reimplementPost: (
    tenantId: string,
    postId: string,
    mode: "auto" | "remix_winner" | "reimplement_underperformer" = "auto",
    runImmediately = false,
    apiKey?: string
  ) =>
    request<Campaign>(
      `/tenants/${tenantId}/strategy/reimplement/${postId}`,
      {
        method: "POST",
        body: JSON.stringify({ mode, run_immediately: runImmediately }),
      },
      apiKey
    ),

  getOAuthAuthorizeUrl: (tenantId: string, platform: string, apiKey?: string) =>
    request<{ platform: string; authorize_url: string; state: string }>(
      `/tenants/${tenantId}/oauth/${platform}/authorize`,
      {},
      apiKey
    ),

  calibrateVoice: (tenantId: string, samples: string[], apiKey?: string) =>
    request<{ tenant_id: string; style_dna: Record<string, unknown>; voice_profile: Record<string, unknown> }>(
      `/tenants/${tenantId}/voice/calibrate`,
      { method: "POST", body: JSON.stringify({ samples }) },
      apiKey
    ),

  getTrends: (tenantId: string, apiKey?: string) =>
    request<{ tenant_id: string; updated_at: string | null; suggestions: TrendSuggestion[] }>(
      `/tenants/${tenantId}/trends`,
      {},
      apiKey
    ),

  scanTrends: (tenantId: string, apiKey?: string) =>
    request<{ tenant_id: string; updated_at: string | null; suggestions: TrendSuggestion[] }>(
      `/tenants/${tenantId}/trends/scan`,
      { method: "POST" },
      apiKey
    ),

  uploadCustomDraftImage: (campaignId: string, draftKey: string, file: File, apiKey?: string) => {
    const form = new FormData();
    form.append("file", file);
    return request<Campaign>(
      `/campaigns/${campaignId}/drafts/${encodeURIComponent(draftKey)}/image`,
      { method: "POST", body: form },
      apiKey
    );
  },
};
