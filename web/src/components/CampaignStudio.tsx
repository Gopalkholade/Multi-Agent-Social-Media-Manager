"use client";

import { useEffect, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  ExternalLink,
  FileText,
  FileUp,
  ImagePlus,
  RefreshCw,
  RotateCcw,
  Send,
  ShieldCheck,
  Sparkles,
  Trash2,
  TrendingUp,
  X,
  XCircle,
} from "lucide-react";
import { api } from "@/lib/api";
import type {
  Campaign,
  FormatType,
  PlatformDraft,
  PlatformName,
  PlatformTarget,
  Tenant,
  TrendSuggestion,
} from "@/lib/types";

interface Props {
  tenant: Tenant;
  apiKey: string;
  onTenantRefresh: () => void;
}

function DraftMediaPreview({
  src,
  alt,
  apiKey,
  badge,
}: {
  src: string;
  alt: string;
  apiKey?: string;
  badge?: string;
}) {
  const [resolvedUrl, setResolvedUrl] = useState<string>(src.startsWith("http") ? src : "");
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (!src) return;
    if (src.startsWith("http")) {
      setResolvedUrl(src);
      setFailed(false);
      return;
    }

    let cancelled = false;
    let objectUrl = "";
    setFailed(false);
    setResolvedUrl("");

    fetch(src, {
      headers: apiKey ? { "X-API-Key": apiKey } : {},
      cache: "no-store",
    })
      .then(async (resp) => {
        if (!resp.ok) throw new Error(String(resp.status));
        return resp.blob();
      })
      .then((blob) => {
        if (cancelled) return;
        objectUrl = URL.createObjectURL(blob);
        setResolvedUrl(objectUrl);
      })
      .catch(() => {
        if (!cancelled) setFailed(true);
      });

    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [src, apiKey]);

  if (failed) {
    return (
      <div className="flex h-20 w-36 items-center justify-center rounded border border-slate-700 bg-slate-900 px-2 text-center text-[10px] text-slate-400">
        Image unavailable — use Swap Image
      </div>
    );
  }
  if (!resolvedUrl) {
    return (
      <div className="flex h-20 w-36 items-center justify-center rounded border border-slate-800 bg-slate-900 text-[10px] text-slate-500">
        Loading visual...
      </div>
    );
  }
  return (
    <div className="relative inline-block">
      <img
        src={resolvedUrl}
        alt={alt}
        onError={() => setFailed(true)}
        className="h-20 w-36 rounded border border-slate-700 object-cover"
      />
      {badge && (
        <span className="absolute bottom-1 left-1 rounded bg-slate-950/80 px-1.5 py-0.5 text-[9px] font-medium text-sky-300">
          {badge}
        </span>
      )}
    </div>
  );
}

const TARGET_PRESETS: Array<{ label: string; platform: PlatformName; format: FormatType }> = [
  { label: "LinkedIn Post", platform: "linkedin", format: "post" },
  { label: "LinkedIn Article", platform: "linkedin", format: "article" },
  { label: "LinkedIn Carousel (PDF)", platform: "linkedin", format: "carousel" },
  { label: "X Single Post", platform: "x", format: "single_post" },
  { label: "X Thread", platform: "x", format: "thread" },
  { label: "FB Page Post", platform: "facebook", format: "page_post" },
  { label: "FB Multi-Photo", platform: "facebook", format: "multi_photo" },
  { label: "FB Faceless Reel", platform: "facebook", format: "reel" },
];

const STATUS_STYLES: Record<string, string> = {
  APPROVED: "border-emerald-500/40 bg-emerald-500/15 text-emerald-300",
  PUBLISHED: "border-sky-500/40 bg-sky-500/15 text-sky-300",
  AWAITING_HITL: "border-amber-500/40 bg-amber-500/15 text-amber-300",
  RUNNING: "border-indigo-500/40 bg-indigo-500/15 text-indigo-300",
  SCHEDULED: "border-violet-500/40 bg-violet-500/15 text-violet-300",
  FAILED: "border-rose-500/40 bg-rose-500/15 text-rose-300",
};

export function CampaignStudio({ tenant, apiKey, onTenantRefresh }: Props) {
  const [campaigns, setCampaigns] = useState<Campaign[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [checkedIds, setCheckedIds] = useState<string[]>([]);
  const [attachedDocs, setAttachedDocs] = useState<
    Array<{ artifact_id: string; title: string; char_count: number }>
  >([]);
  const [uploadingDocs, setUploadingDocs] = useState(false);
  const [rawSeed, setRawSeed] = useState("");
  const [selectedKeys, setSelectedKeys] = useState<string[]>(["linkedin:post"]);
  const [qualityBoost, setQualityBoost] = useState(false);
  const [execMode, setExecMode] = useState<"queue" | "inline" | "schedule" | "best_time">("queue");
  const [scheduledAt, setScheduledAt] = useState("");
  const [staggerMinutes, setStaggerMinutes] = useState(0);
  const [trends, setTrends] = useState<TrendSuggestion[]>([]);
  const [scanningTrends, setScanningTrends] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [loading, setLoading] = useState(false);
  const [actionMsg, setActionMsg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [editedDrafts, setEditedDrafts] = useState<Record<string, PlatformDraft>>({});

  async function loadCampaigns() {
    setLoading(true);
    try {
      const data = await api.listCampaigns(tenant.tenant_id, apiKey || undefined);
      setCampaigns(data.campaigns);
      setCheckedIds((prev) =>
        prev.filter((id) => data.campaigns.some((c) => c.campaign_id === id))
      );
      if (data.campaigns.length > 0 && !data.campaigns.some((c) => c.campaign_id === selectedId)) {
        setSelectedId(data.campaigns[0].campaign_id);
      } else if (data.campaigns.length === 0) {
        setSelectedId(null);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load campaigns");
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    setSelectedId(null);
    setCheckedIds([]);
    setAttachedDocs([]);
    loadCampaigns();
    api.getTrends(tenant.tenant_id, apiKey || undefined)
      .then((res) => setTrends(res.suggestions || []))
      .catch(() => setTrends([]));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tenant.tenant_id]);

  // Poll automatically while any campaign is RUNNING
  useEffect(() => {
    if (!campaigns.some((c) => c.status === "RUNNING")) return;
    const timer = setInterval(loadCampaigns, 4000);
    return () => clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [campaigns, tenant.tenant_id]);

  const activeCampaign = campaigns.find((c) => c.campaign_id === selectedId) ?? null;

  useEffect(() => {
    if (activeCampaign) {
      setEditedDrafts(structuredClone(activeCampaign.drafts || {}));
    } else {
      setEditedDrafts({});
    }
  }, [activeCampaign?.campaign_id, activeCampaign?.status]);

  function toggleTarget(key: string) {
    setSelectedKeys((prev) =>
      prev.includes(key) ? prev.filter((item) => item !== key) : [...prev, key]
    );
  }

  async function handleDocAttach(e: React.ChangeEvent<HTMLInputElement>) {
    const files = e.target.files;
    if (!files || files.length === 0) return;
    setUploadingDocs(true);
    setError(null);
    setActionMsg(null);
    try {
      const uploaded: Array<{ artifact_id: string; title: string; char_count: number }> = [];
      for (const file of Array.from(files)) {
        const res = await api.uploadProofArtifact(
          tenant.tenant_id,
          file,
          { artifact_type: "document" },
          apiKey || undefined
        );
        uploaded.push({
          artifact_id: res.artifact_id,
          title: res.title,
          char_count: res.char_count,
        });
      }
      setAttachedDocs((prev) => [...prev, ...uploaded]);
      setActionMsg(`Attached ${uploaded.length} study document(s) to this campaign.`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to upload study document");
    } finally {
      setUploadingDocs(false);
      e.target.value = "";
    }
  }

  async function handleScanTrends() {
    setScanningTrends(true);
    setError(null);
    try {
      const res = await api.scanTrends(tenant.tenant_id, apiKey || undefined);
      setTrends(res.suggestions || []);
      setActionMsg(`Found ${res.suggestions.length} fresh non-duplicate trend(s).`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to scan trends");
    } finally {
      setScanningTrends(false);
    }
  }

  async function handleSwapImage(campaignId: string, draftKey: string, file: File) {
    setSubmitting(true);
    setError(null);
    setActionMsg(null);
    try {
      const updated = await api.uploadCustomDraftImage(campaignId, draftKey, file, apiKey || undefined);
      setCampaigns((prev) =>
        prev.map((c) => (c.campaign_id === updated.campaign_id ? updated : c))
      );
      setEditedDrafts(structuredClone(updated.drafts || {}));
      setActionMsg(updated.confirmation_message || `Updated visual on ${draftKey}.`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to upload image");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    const effectiveSeed =
      rawSeed.trim() ||
      (attachedDocs.length > 0
        ? `Social campaign based on study document(s): ${attachedDocs.map((d) => d.title).join(", ")}`
        : "");
    if (!effectiveSeed) return;
    setSubmitting(true);
    setError(null);
    setActionMsg(null);
    try {
      const targets: PlatformTarget[] = selectedKeys.map((k) => {
        const [platform, format_type] = k.split(":") as [PlatformName, FormatType];
        return {
          platform,
          format_type,
          first_comment_link: platform === "facebook",
        };
      });

      const created = await api.createCampaign(
        {
          tenant_id: tenant.tenant_id,
          raw_seed: effectiveSeed,
          quality_boost: qualityBoost,
          selected_targets: targets,
          attached_artifact_ids: attachedDocs.map((d) => d.artifact_id),
          run_immediately: execMode === "inline",
          scheduled_at:
            execMode === "schedule" && scheduledAt ? new Date(scheduledAt).toISOString() : null,
          auto_schedule_best_time: execMode === "best_time",
          stagger_minutes: staggerMinutes,
        },
        apiKey || undefined
      );
      setRawSeed("");
      setAttachedDocs([]);
      setCampaigns((prev) => [created, ...prev]);
      setSelectedId(created.campaign_id);
      setActionMsg(`Campaign created (${created.status}).`);
      onTenantRefresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to submit campaign");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleHitl(action: "approve" | "reject") {
    if (!activeCampaign) return;
    setSubmitting(true);
    setError(null);
    setActionMsg(null);
    try {
      const updated = await api.hitlDecision(
        activeCampaign.campaign_id,
        action,
        action === "approve" ? editedDrafts : undefined,
        apiKey || undefined
      );
      setCampaigns((prev) =>
        prev.map((c) => (c.campaign_id === updated.campaign_id ? updated : c))
      );
      setActionMsg(updated.confirmation_message || `Campaign ${updated.status}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "HITL action failed");
    } finally {
      setSubmitting(false);
    }
  }

  function toggleChecked(campaignId: string) {
    setCheckedIds((prev) =>
      prev.includes(campaignId)
        ? prev.filter((id) => id !== campaignId)
        : [...prev, campaignId]
    );
  }

  function toggleSelectAll() {
    if (checkedIds.length === campaigns.length && campaigns.length > 0) {
      setCheckedIds([]);
    } else {
      setCheckedIds(campaigns.map((c) => c.campaign_id));
    }
  }

  function selectAllFailed() {
    setCheckedIds(campaigns.filter((c) => c.status === "FAILED").map((c) => c.campaign_id));
  }

  async function handleRetry(campaignId: string, mode: "auto" | "publish" | "full" = "auto") {
    setSubmitting(true);
    setError(null);
    setActionMsg(null);
    try {
      const updated = await api.retryCampaign(campaignId, mode, false, apiKey || undefined);
      setCampaigns((prev) =>
        prev.map((c) => (c.campaign_id === updated.campaign_id ? updated : c))
      );
      setSelectedId(updated.campaign_id);
      setActionMsg(updated.confirmation_message || `Retry triggered (${updated.status}).`);
      onTenantRefresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Retry failed");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleDeleteSingle(campaignId: string) {
    setSubmitting(true);
    setError(null);
    setActionMsg(null);
    try {
      await api.deleteCampaign(campaignId, apiKey || undefined);
      const remaining = campaigns.filter((c) => c.campaign_id !== campaignId);
      setCampaigns(remaining);
      setCheckedIds((prev) => prev.filter((id) => id !== campaignId));
      if (selectedId === campaignId) {
        setSelectedId(remaining[0]?.campaign_id ?? null);
      }
      setActionMsg("Deleted 1 campaign.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Delete failed");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleBulkDelete() {
    if (checkedIds.length === 0) return;
    setSubmitting(true);
    setError(null);
    setActionMsg(null);
    try {
      const res = await api.bulkDeleteCampaigns(checkedIds, apiKey || undefined);
      const deletedSet = new Set(res.deleted_ids);
      const remaining = campaigns.filter((c) => !deletedSet.has(c.campaign_id));
      setCampaigns(remaining);
      setCheckedIds([]);
      if (selectedId && deletedSet.has(selectedId)) {
        setSelectedId(remaining[0]?.campaign_id ?? null);
      }
      setActionMsg(`Deleted ${res.deleted_count} campaign(s).`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Bulk delete failed");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleRetrySelectedFailed() {
    const failedSelected = campaigns.filter(
      (c) => checkedIds.includes(c.campaign_id) && c.status === "FAILED"
    );
    if (failedSelected.length === 0) return;
    setSubmitting(true);
    setError(null);
    setActionMsg(null);
    try {
      const updatedMap = new Map<string, Campaign>();
      for (const camp of failedSelected) {
        const updated = await api.retryCampaign(camp.campaign_id, "auto", false, apiKey || undefined);
        updatedMap.set(updated.campaign_id, updated);
      }
      setCampaigns((prev) => prev.map((c) => updatedMap.get(c.campaign_id) ?? c));
      setActionMsg(`Retried ${updatedMap.size} failed campaign(s).`);
      onTenantRefresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Batch retry failed");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="space-y-6">
      {/* Seed Submission Card */}
      <form
        onSubmit={handleSubmit}
        className="rounded-2xl border border-slate-800 bg-slate-900/70 p-5 shadow-lg"
      >
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-base font-semibold text-white">Launch Multi-Agent Campaign</h2>
            <p className="text-xs text-slate-400">
              Researcher → Formatter → Creator → Auditor + Legal + Penalizer + Moderator
            </p>
          </div>
          <label className="flex cursor-pointer items-center gap-2 rounded-full border border-amber-500/30 bg-amber-500/10 px-3 py-1 text-xs font-medium text-amber-300">
            <input
              type="checkbox"
              checked={qualityBoost}
              onChange={(e) => setQualityBoost(e.target.checked)}
              className="rounded border-slate-700"
            />
            <Sparkles className="h-3.5 w-3.5" />
            Quality Boost (PRO up to $0.50)
          </label>
        </div>

        {/* Proactive Trend Watcher */}
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-slate-800 bg-slate-950/60 px-3 py-2 text-xs">
          <div className="flex flex-wrap items-center gap-2">
            <span className="inline-flex items-center gap-1 font-semibold text-violet-300">
              <TrendingUp className="h-3.5 w-3.5" />
              Trends:
            </span>
            {trends.length === 0 ? (
              <span className="text-[11px] text-slate-500">Click Scan Trends for fresh seeds</span>
            ) : (
              trends.slice(0, 3).map((t, i) => (
                <button
                  key={i}
                  type="button"
                  onClick={() => setRawSeed(t.suggested_seed)}
                  title={t.summary}
                  className="max-w-[240px] truncate rounded-lg border border-violet-500/30 bg-violet-500/10 px-2 py-0.5 text-[11px] text-violet-200 hover:bg-violet-500/20"
                >
                  {t.title}
                </button>
              ))
            )}
          </div>
          <button
            type="button"
            disabled={scanningTrends}
            onClick={handleScanTrends}
            className="rounded-lg border border-slate-700 px-2.5 py-1 text-[11px] text-slate-300 hover:bg-slate-800 hover:text-white disabled:opacity-50"
          >
            {scanningTrends ? "Scanning..." : "Scan Trends"}
          </button>
        </div>

        <textarea
          required={attachedDocs.length === 0}
          rows={3}
          value={rawSeed}
          onChange={(e) => setRawSeed(e.target.value)}
          placeholder="Enter topic seed, engineering teardown, or thesis (optional if study document attached)..."
          className="w-full rounded-xl border border-slate-700 bg-slate-950 p-3 text-sm text-slate-100 placeholder-slate-500 outline-none focus:border-sky-500"
        />

        {/* Campaign Study Document Upload */}
        <div className="mt-3 rounded-xl border border-dashed border-slate-700 bg-slate-950/60 p-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 text-xs text-slate-300">
              <FileUp className="h-3.5 w-3.5 text-sky-400" />
              <span>Attach campaign study document(s)</span>
              <span className="text-[11px] text-slate-500">
                (.pdf, .docx, .txt, .md, .csv, .json)
              </span>
            </div>
            <label className="cursor-pointer rounded-lg border border-sky-500/40 bg-sky-500/15 px-3 py-1 text-[11px] font-semibold text-sky-200 hover:bg-sky-500/25">
              {uploadingDocs ? "Extracting..." : "Upload Study File"}
              <input
                type="file"
                multiple
                disabled={uploadingDocs || submitting}
                accept=".pdf,.docx,.txt,.md,.markdown,.csv,.tsv,.json,.log,.yaml,.yml"
                onChange={handleDocAttach}
                className="hidden"
              />
            </label>
          </div>
          {attachedDocs.length > 0 && (
            <div className="mt-2.5 flex flex-wrap gap-2">
              {attachedDocs.map((doc) => (
                <span
                  key={doc.artifact_id}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-emerald-500/35 bg-emerald-500/10 px-2.5 py-1 text-[11px] text-emerald-200"
                >
                  <FileText className="h-3 w-3 text-emerald-400" />
                  <span>{doc.title}</span>
                  <span className="text-[10px] text-emerald-400/80">
                    ({Math.max(1, Math.round(doc.char_count / 1000))}k chars)
                  </span>
                  <button
                    type="button"
                    aria-label={`Remove ${doc.title}`}
                    onClick={() =>
                      setAttachedDocs((prev) =>
                        prev.filter((item) => item.artifact_id !== doc.artifact_id)
                      )
                    }
                    className="rounded p-0.5 text-emerald-300/80 hover:bg-emerald-500/20 hover:text-white"
                  >
                    <X className="h-3 w-3" />
                  </button>
                </span>
              ))}
            </div>
          )}
        </div>

        <div className="mt-4 flex flex-wrap items-center gap-2">
          <span className="text-xs font-medium text-slate-400">
            Targets (leave empty for AI Auto-Select):
          </span>
          {TARGET_PRESETS.map((p) => {
            const key = `${p.platform}:${p.format}`;
            const active = selectedKeys.includes(key);
            return (
              <button
                key={key}
                type="button"
                onClick={() => toggleTarget(key)}
                className={`rounded-lg border px-2.5 py-1 text-xs transition ${
                  active
                    ? "border-sky-500/60 bg-sky-500/20 text-sky-200"
                    : "border-slate-800 bg-slate-950 text-slate-400 hover:border-slate-700"
                }`}
              >
                {p.label}
              </button>
            );
          })}
        </div>

        <div className="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-slate-800/80 pt-4">
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <select
              value={execMode}
              onChange={(e) =>
                setExecMode(e.target.value as "queue" | "inline" | "schedule" | "best_time")
              }
              className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-200"
            >
              <option value="queue">Background ARQ Queue (Recommended)</option>
              <option value="best_time">Auto-Schedule Best Engagement Window</option>
              <option value="inline">Run Inline Now (Sync Wait)</option>
              <option value="schedule">Schedule Custom Time</option>
            </select>
            {execMode === "schedule" && (
              <input
                type="datetime-local"
                required
                value={scheduledAt}
                onChange={(e) => setScheduledAt(e.target.value)}
                className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-slate-200"
              />
            )}
            <select
              value={staggerMinutes}
              onChange={(e) => setStaggerMinutes(Number(e.target.value))}
              className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-2 text-slate-300"
            >
              <option value={0}>Publish All Platforms Together</option>
              <option value={60}>Stagger Cross-Posts (+60m each)</option>
              <option value={90}>Stagger Cross-Posts (+90m each)</option>
              <option value={180}>Stagger Cross-Posts (+3h each)</option>
            </select>
          </div>

          <button
            type="submit"
            disabled={submitting}
            className="inline-flex items-center gap-2 rounded-xl bg-sky-500 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
          >
            <Send className="h-3.5 w-3.5" />
            {submitting ? "Submitting..." : "Start Campaign"}
          </button>
        </div>

        {error && (
          <p className="mt-3 rounded-lg border border-rose-500/40 bg-rose-950/40 px-3 py-2 text-xs text-rose-300">
            {error}
          </p>
        )}
        {actionMsg && (
          <p className="mt-3 rounded-lg border border-emerald-500/30 bg-emerald-950/30 px-3 py-2 text-xs text-emerald-300">
            {actionMsg}
          </p>
        )}
      </form>

      {/* Split View: Campaign List + Inspector */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
        <div className="space-y-3 lg:col-span-4">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              {campaigns.length > 0 && (
                <input
                  type="checkbox"
                  aria-label="Select all campaigns"
                  checked={checkedIds.length === campaigns.length && campaigns.length > 0}
                  onChange={toggleSelectAll}
                  className="h-3.5 w-3.5 rounded border-slate-700 bg-slate-950 accent-sky-500"
                />
              )}
              <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                Campaigns ({campaigns.length})
              </h3>
            </div>
            <div className="flex items-center gap-1.5">
              {campaigns.some((c) => c.status === "FAILED") && (
                <button
                  type="button"
                  onClick={selectAllFailed}
                  className="rounded-lg border border-rose-500/30 bg-rose-950/30 px-2 py-1 text-[11px] text-rose-300 hover:bg-rose-950/60"
                >
                  Select Failed
                </button>
              )}
              <button
                onClick={loadCampaigns}
                className="inline-flex items-center gap-1 rounded-lg border border-slate-800 px-2 py-1 text-[11px] text-slate-400 hover:bg-slate-800 hover:text-white"
              >
                <RefreshCw className={`h-3 w-3 ${loading ? "animate-spin" : ""}`} />
                Refresh
              </button>
            </div>
          </div>

          {checkedIds.length > 0 && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-slate-700 bg-slate-900 px-3 py-2 text-xs">
              <span className="font-medium text-slate-200">
                {checkedIds.length} selected
              </span>
              <div className="flex flex-wrap items-center gap-1.5">
                {campaigns.some(
                  (c) => checkedIds.includes(c.campaign_id) && c.status === "FAILED"
                ) && (
                  <button
                    type="button"
                    disabled={submitting}
                    onClick={handleRetrySelectedFailed}
                    className="inline-flex items-center gap-1 rounded-lg border border-amber-500/40 bg-amber-500/15 px-2.5 py-1 text-[11px] font-medium text-amber-300 hover:bg-amber-500/25 disabled:opacity-50"
                  >
                    <RotateCcw className="h-3 w-3" />
                    Retry Failed
                  </button>
                )}
                <button
                  type="button"
                  disabled={submitting}
                  onClick={handleBulkDelete}
                  className="inline-flex items-center gap-1 rounded-lg border border-rose-500/40 bg-rose-500/20 px-2.5 py-1 text-[11px] font-semibold text-rose-200 hover:bg-rose-500/30 disabled:opacity-50"
                >
                  <Trash2 className="h-3 w-3" />
                  Delete Selected
                </button>
                <button
                  type="button"
                  onClick={() => setCheckedIds([])}
                  className="rounded-lg border border-slate-700 px-2 py-1 text-[11px] text-slate-400 hover:text-white"
                >
                  Clear
                </button>
              </div>
            </div>
          )}

          <div className="max-h-[680px] space-y-2 overflow-y-auto pr-1">
            {campaigns.length === 0 && (
              <div className="rounded-xl border border-dashed border-slate-800 p-6 text-center text-xs text-slate-500">
                No campaigns yet for this workspace.
              </div>
            )}
            {campaigns.map((camp) => {
              const selected = camp.campaign_id === selectedId;
              const checked = checkedIds.includes(camp.campaign_id);
              return (
                <div
                  key={camp.campaign_id}
                  role="button"
                  tabIndex={0}
                  onClick={() => setSelectedId(camp.campaign_id)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") setSelectedId(camp.campaign_id);
                  }}
                  className={`w-full cursor-pointer rounded-xl border p-3.5 text-left transition ${
                    selected
                      ? "border-sky-500/60 bg-slate-900"
                      : "border-slate-800/80 bg-slate-900/40 hover:border-slate-700"
                  }`}
                >
                  <div className="mb-1.5 flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <input
                        type="checkbox"
                        aria-label={`Select campaign ${camp.raw_seed}`}
                        checked={checked}
                        onClick={(e) => e.stopPropagation()}
                        onChange={() => toggleChecked(camp.campaign_id)}
                        className="h-3.5 w-3.5 rounded border-slate-700 bg-slate-950 accent-sky-500"
                      />
                      <span
                        className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold ${
                          STATUS_STYLES[camp.status] || "border-slate-700 text-slate-300"
                        }`}
                      >
                        {camp.status}
                      </span>
                    </div>
                    <div className="flex items-center gap-1.5">
                      <span className="text-[11px] text-slate-500">
                        ${camp.usd_spent.toFixed(4)}
                      </span>
                      {camp.status === "FAILED" && (
                        <button
                          type="button"
                          title="Retry campaign"
                          disabled={submitting}
                          onClick={(e) => {
                            e.stopPropagation();
                            handleRetry(camp.campaign_id, "auto");
                          }}
                          className="rounded p-1 text-amber-400 hover:bg-amber-500/20"
                        >
                          <RotateCcw className="h-3 w-3" />
                        </button>
                      )}
                      <button
                        type="button"
                        title="Delete campaign"
                        disabled={submitting}
                        onClick={(e) => {
                          e.stopPropagation();
                          handleDeleteSingle(camp.campaign_id);
                        }}
                        className="rounded p-1 text-slate-500 hover:bg-rose-500/20 hover:text-rose-300"
                      >
                        <Trash2 className="h-3 w-3" />
                      </button>
                    </div>
                  </div>
                  <p className="line-clamp-2 text-xs font-medium text-slate-200">{camp.raw_seed}</p>
                  {camp.status === "FAILED" && camp.failure_reason && (
                    <p className="mt-1.5 line-clamp-2 rounded-lg border border-rose-500/25 bg-rose-950/35 px-2 py-1 text-[11px] text-rose-300">
                      {camp.failure_reason}
                    </p>
                  )}
                  <div className="mt-2 flex items-center gap-2 text-[10px] text-slate-500">
                    <span>{camp.selected_targets.length || "Auto"} targets</span>
                    <span>•</span>
                    <span>Retries: {camp.retry_count}</span>
                    {camp.quality_boost && (
                      <span className="text-amber-400">• Boosted</span>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </div>

        {/* Campaign Inspector */}
        <div className="lg:col-span-8">
          {!activeCampaign ? (
            <div className="flex h-64 items-center justify-center rounded-2xl border border-dashed border-slate-800 text-xs text-slate-500">
              Select a campaign to inspect evidence, verification gates, and drafts.
            </div>
          ) : (
            <div className="space-y-5 rounded-2xl border border-slate-800 bg-slate-900/60 p-5">
              <div className="flex flex-wrap items-start justify-between gap-3 border-b border-slate-800 pb-4">
                <div>
                  <div className="flex items-center gap-2">
                    <span
                      className={`rounded-full border px-2.5 py-0.5 text-xs font-semibold ${
                        STATUS_STYLES[activeCampaign.status] || "border-slate-700 text-slate-300"
                      }`}
                    >
                      {activeCampaign.status}
                    </span>
                    <span className="font-mono text-[11px] text-slate-500">
                      {activeCampaign.campaign_id}
                    </span>
                  </div>
                  <h3 className="mt-2 text-sm font-semibold text-white">
                    {activeCampaign.raw_seed}
                  </h3>
                  {activeCampaign.scheduled_at && (
                    <p className="mt-1 flex items-center gap-1 text-xs text-violet-300">
                      <Clock className="h-3.5 w-3.5" />
                      Scheduled: {new Date(activeCampaign.scheduled_at).toLocaleString()}
                    </p>
                  )}
                </div>

                <div className="flex flex-col items-end gap-2 text-right text-xs text-slate-400">
                  <div>Spend: ${activeCampaign.usd_spent.toFixed(4)}</div>
                  <div>Billing: {activeCampaign.billing_source}</div>
                  <div>Retries: {activeCampaign.retry_count} / 2</div>
                  <div className="flex flex-wrap justify-end gap-2 pt-1">
                    {activeCampaign.status === "FAILED" && (
                      <button
                        type="button"
                        disabled={submitting}
                        onClick={() => handleRetry(activeCampaign.campaign_id, "auto")}
                        className="inline-flex items-center gap-1 rounded-lg border border-amber-500/40 bg-amber-500/15 px-2.5 py-1 text-[11px] font-semibold text-amber-200 hover:bg-amber-500/25 disabled:opacity-50"
                      >
                        <RotateCcw className="h-3 w-3" />
                        Retry
                      </button>
                    )}
                    <button
                      type="button"
                      disabled={submitting}
                      onClick={() => handleDeleteSingle(activeCampaign.campaign_id)}
                      className="inline-flex items-center gap-1 rounded-lg border border-rose-500/35 bg-rose-500/10 px-2.5 py-1 text-[11px] font-semibold text-rose-300 hover:bg-rose-500/20 disabled:opacity-50"
                    >
                      <Trash2 className="h-3 w-3" />
                      Delete
                    </button>
                  </div>
                </div>
              </div>

              {/* Failure Reason Banner + Retry Actions */}
              {activeCampaign.status === "FAILED" && (
                <div className="rounded-xl border border-rose-500/40 bg-rose-950/35 p-4 text-xs">
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="space-y-1">
                      <div className="flex items-center gap-1.5 font-semibold text-rose-200">
                        <AlertTriangle className="h-4 w-4 text-rose-400" />
                        Why This Campaign Failed
                      </div>
                      <p className="leading-relaxed text-rose-200/90">
                        {activeCampaign.failure_reason ||
                          "Campaign failed (check verification gates, OAuth connections in Channels & Keys, or worker logs)."}
                      </p>
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      {Object.keys(activeCampaign.drafts || {}).length > 0 && (
                        <button
                          type="button"
                          disabled={submitting}
                          onClick={() => handleRetry(activeCampaign.campaign_id, "publish")}
                          className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-500 px-3 py-1.5 text-[11px] font-semibold text-slate-950 hover:bg-emerald-400 disabled:opacity-50"
                        >
                          <RotateCcw className="h-3.5 w-3.5" />
                          Retry Publish
                        </button>
                      )}
                      <button
                        type="button"
                        disabled={submitting}
                        onClick={() => handleRetry(activeCampaign.campaign_id, "full")}
                        className="inline-flex items-center gap-1.5 rounded-lg border border-amber-500/40 bg-amber-500/15 px-3 py-1.5 text-[11px] font-semibold text-amber-200 hover:bg-amber-500/25 disabled:opacity-50"
                      >
                        <RefreshCw className="h-3.5 w-3.5" />
                        Full Re-run
                      </button>
                    </div>
                  </div>
                </div>
              )}

              {/* Angle + Dedup */}
              {activeCampaign.selected_angle && (
                <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-3.5 text-xs">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-semibold text-slate-200">
                      Angle ({activeCampaign.selected_angle.angle_type})
                    </span>
                    <span className="text-slate-400">
                      60d Cosine Sim:{" "}
                      {activeCampaign.selected_angle.max_similarity_60d.toFixed(2)}
                      {activeCampaign.selected_angle.pivoted && (
                        <span className="ml-2 rounded bg-amber-500/20 px-1.5 py-0.5 text-amber-300">
                          Pivoted
                        </span>
                      )}
                    </span>
                  </div>
                  <p className="mt-1 text-slate-300">{activeCampaign.selected_angle.thesis}</p>
                </div>
              )}

              {/* Triple Verification Gates */}
              <div>
                <h4 className="mb-2 flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-slate-400">
                  <ShieldCheck className="h-3.5 w-3.5 text-sky-400" />
                  Verification & Moderation Gates
                </h4>
                <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                  {(
                    ["preflight", "audit", "legal", "penalizer", "moderator", "publish"] as const
                  ).map(
                    (gateKey) => {
                      const gate = activeCampaign.gate_reports?.[gateKey];
                      if (!gate) return null;
                      const passed = gate.passed;
                      return (
                        <div
                          key={gateKey}
                          className={`rounded-xl border p-3 text-xs ${
                            passed
                              ? "border-emerald-500/25 bg-emerald-950/20"
                              : "border-rose-500/35 bg-rose-950/25"
                          }`}
                        >
                          <div className="flex items-center justify-between">
                            <span className="font-semibold uppercase text-slate-200">
                              {gateKey}
                            </span>
                            <span className="flex items-center gap-1 font-medium">
                              {passed ? (
                                <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400" />
                              ) : (
                                <AlertTriangle className="h-3.5 w-3.5 text-rose-400" />
                              )}
                              {"score" in gate ? `${gate.score}/10` : passed ? "PASS" : "FAIL"}
                            </span>
                          </div>
                          {"feedback" in gate && gate.feedback && (
                            <p className="mt-1 text-[11px] text-slate-300">{gate.feedback}</p>
                          )}
                          {"flagged_reasons" in gate &&
                            gate.flagged_reasons &&
                            gate.flagged_reasons.length > 0 && (
                              <p className="mt-1 text-[11px] text-rose-300">
                                {gate.flagged_reasons.join(", ")}
                              </p>
                            )}
                          {"missing_oauth_platforms" in gate &&
                            gate.missing_oauth_platforms && (
                              <p className="mt-1 text-[11px] text-rose-300">
                                Missing OAuth: {gate.missing_oauth_platforms.join(", ")}
                              </p>
                            )}
                          {"errors" in gate && gate.errors && gate.errors.length > 0 && (
                            <p className="mt-1 text-[11px] text-rose-300">
                              {gate.errors.join("; ")}
                            </p>
                          )}
                        </div>
                      );
                    }
                  )}
                </div>
              </div>

              {/* Evidence Ledger */}
              {activeCampaign.evidence_ledger.length > 0 && (
                <div>
                  <h4 className="mb-2 text-xs font-semibold uppercase tracking-wider text-slate-400">
                    EvidenceLedger ({activeCampaign.evidence_ledger.length} verified claims)
                  </h4>
                  <div className="space-y-1.5">
                    {activeCampaign.evidence_ledger.map((ev) => (
                      <div
                        key={ev.claim_id}
                        className="flex items-start justify-between gap-2 rounded-lg border border-slate-800 bg-slate-950/50 px-3 py-2 text-xs"
                      >
                        <div>
                          <span className="mr-2 rounded bg-sky-500/15 px-1.5 py-0.5 font-mono text-[10px] text-sky-300">
                            {ev.claim_id}
                          </span>
                          <span className="text-slate-300">{ev.statement}</span>
                        </div>
                        {ev.source_url && (
                          <a
                            href={ev.source_url}
                            target="_blank"
                            rel="noreferrer"
                            className="shrink-0 text-sky-400 hover:text-sky-300"
                          >
                            <ExternalLink className="h-3.5 w-3.5" />
                          </a>
                        )}
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {/* Editable Drafts + HITL Controls */}
              {Object.keys(editedDrafts).length > 0 && (
                <div className="space-y-3">
                  <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                    Platform Drafts
                  </h4>
                  {Object.entries(editedDrafts).map(([key, draft]) => {
                    const hookLen = (draft.body_copy.split("\n")[0] || "").trim().length;
                    const tagMatches = draft.body_copy.match(/(?:^|\s)#([A-Za-z][A-Za-z0-9_]{1,39})/g) || [];
                    return (
                      <div
                        key={key}
                        className="space-y-2 rounded-xl border border-slate-800 bg-slate-950/80 p-3.5"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="font-semibold text-sky-300">{key}</span>
                            <span className="rounded bg-slate-900 px-1.5 py-0.5 text-[10px] text-slate-300">
                              Hook: {hookLen} chars
                            </span>
                            <span className="rounded bg-slate-900 px-1.5 py-0.5 text-[10px] text-slate-300">
                              Tags: {(draft.hashtags?.length || tagMatches.length)}
                            </span>
                            {draft.media_assets.length > 0 && (
                              <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] text-emerald-300">
                                Visual Attached
                              </span>
                            )}
                          </div>
                          <div className="flex items-center gap-2">
                            <button
                              type="button"
                              onClick={() => {
                                const cleaned = draft.body_copy
                                  .replace(/\*\*(.+?)\*\*/g, "$1")
                                  .replace(/^[-*]\s+/gm, "→ ")
                                  .replace(/^[ ]{2,}[-*]\s+/gm, "  • ")
                                  .replace(/\n{3,}/g, "\n\n")
                                  .trim();
                                setEditedDrafts((prev) => ({
                                  ...prev,
                                  [key]: { ...prev[key], body_copy: cleaned },
                                }));
                              }}
                              className="rounded border border-slate-700 px-2 py-0.5 text-[10px] text-slate-300 hover:bg-slate-800 hover:text-white"
                            >
                              Auto-Format Spacing
                            </button>
                            <span className="text-[11px] text-slate-400">
                              Cited: {draft.cited_claim_ids.join(", ") || "none"}
                            </span>
                          </div>
                        </div>
                        {draft.hook_variants && draft.hook_variants.length > 0 && (
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="text-[10px] font-medium text-slate-400">
                              Hook A/B:
                            </span>
                            {draft.hook_variants.map((hook, hIdx) => (
                              <button
                                key={hIdx}
                                type="button"
                                title={hook}
                                onClick={() => {
                                  const lines = draft.body_copy.split("\n");
                                  if (lines.length > 1) {
                                    lines[0] = hook;
                                  } else {
                                    lines.unshift(hook + "\n");
                                  }
                                  setEditedDrafts((prev) => ({
                                    ...prev,
                                    [key]: { ...prev[key], body_copy: lines.join("\n") },
                                  }));
                                }}
                                className="max-w-[260px] truncate rounded border border-amber-500/35 bg-amber-500/10 px-2 py-0.5 text-[10px] text-amber-200 hover:bg-amber-500/20"
                              >
                                Hook {hIdx === 0 ? "A" : "B"}: {hook}
                              </button>
                            ))}
                          </div>
                        )}
                        <textarea
                          rows={6}
                          value={draft.body_copy}
                          onChange={(e) =>
                            setEditedDrafts((prev) => ({
                              ...prev,
                              [key]: { ...prev[key], body_copy: e.target.value },
                            }))
                          }
                          className="w-full rounded-lg border border-slate-800 bg-slate-900 p-2.5 text-xs leading-relaxed text-slate-100 outline-none focus:border-sky-500"
                        />
                        {draft.hashtags && draft.hashtags.length > 0 && (
                          <div className="flex flex-wrap gap-1.5">
                            {draft.hashtags.map((tag) => (
                              <span
                                key={tag}
                                className="rounded bg-sky-500/10 px-2 py-0.5 text-[10px] text-sky-300"
                              >
                                {tag}
                              </span>
                            ))}
                          </div>
                        )}
                        {draft.first_comment !== null && (
                          <div>
                            <label className="mb-1 block text-[11px] text-slate-400">
                              First Comment (Outbound Link)
                            </label>
                            <input
                              value={draft.first_comment || ""}
                              onChange={(e) =>
                                setEditedDrafts((prev) => ({
                                  ...prev,
                                  [key]: { ...prev[key], first_comment: e.target.value },
                                }))
                              }
                              className="w-full rounded-lg border border-slate-800 bg-slate-900 px-2.5 py-1.5 text-xs text-slate-200"
                            />
                          </div>
                        )}
                        <div className="flex flex-wrap items-center justify-between gap-2 pt-1 text-[11px] text-slate-400">
                          <div className="flex flex-wrap items-center gap-2">
                            {draft.media_assets.map((m, mIdx) => {
                              const rawUrl = String(m.public_url || "");
                              const rawPath = String(m.path || "");
                              const fname =
                                String(m.filename || "") || (rawPath ? rawPath.split(/[\\/]/).pop() || "" : "");
                              const imgSrc = rawUrl.startsWith("http")
                                ? rawUrl
                                : fname
                                ? `/api/backend/campaigns/${activeCampaign.campaign_id}/media/${encodeURIComponent(fname)}?draft_key=${encodeURIComponent(key)}`
                                : "";
                              const isImg =
                                String(m.mime_type || m.type || "").includes("png") ||
                                String(m.mime_type || m.type || "").includes("image") ||
                                /\.(png|jpg|jpeg|webp|gif)$/i.test(fname || "");
                              const sourceVal = String(m.source || "");
                              const badge =
                                sourceVal === "web_search"
                                  ? "Web photo"
                                  : m.filename
                                  ? "Custom"
                                  : undefined;
                              return isImg && imgSrc ? (
                                <DraftMediaPreview
                                  key={`${key}-${imgSrc}-${mIdx}`}
                                  src={imgSrc}
                                  alt={`${key} visual`}
                                  apiKey={apiKey}
                                  badge={badge}
                                />
                              ) : (
                                <span key={mIdx}>{rawUrl || rawPath || String(m.type)}</span>
                              );
                            })}
                          </div>
                          <label className="inline-flex cursor-pointer items-center gap-1 rounded border border-slate-700 px-2 py-1 text-[10px] text-slate-300 hover:bg-slate-800 hover:text-white">
                            <ImagePlus className="h-3 w-3 text-sky-400" />
                            Swap Image
                            <input
                              type="file"
                              accept=".png,.jpg,.jpeg,.webp,.gif"
                              className="hidden"
                              onChange={(e) => {
                                const f = e.target.files?.[0];
                                if (f) handleSwapImage(activeCampaign.campaign_id, key, f);
                                e.target.value = "";
                              }}
                            />
                          </label>
                        </div>
                      </div>
                    );
                  })}

                  {activeCampaign.status === "AWAITING_HITL" && (
                    <div className="flex flex-wrap justify-end gap-2 pt-2">
                      <button
                        type="button"
                        disabled={submitting}
                        onClick={() => handleHitl("reject")}
                        className="inline-flex items-center gap-1.5 rounded-xl border border-rose-500/40 bg-rose-500/15 px-4 py-2 text-xs font-semibold text-rose-300 hover:bg-rose-500/25 disabled:opacity-50"
                      >
                        <XCircle className="h-3.5 w-3.5" />
                        Reject
                      </button>
                      <button
                        type="button"
                        disabled={submitting}
                        onClick={() => handleHitl("approve")}
                        className="inline-flex items-center gap-1.5 rounded-xl bg-emerald-500 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-emerald-400 disabled:opacity-50"
                      >
                        <CheckCircle2 className="h-3.5 w-3.5" />
                        Approve & Publish
                      </button>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
