"use client";

import { useState } from "react";
import { KeyRound, Sparkles, X } from "lucide-react";
import { api } from "@/lib/api";
import type { ServiceTier, Tenant, WorkspaceMode } from "@/lib/types";

interface Props {
  open: boolean;
  tenant: Tenant;
  apiKey: string;
  onClose: () => void;
  onUpdated: (tenant: Tenant) => void;
}

export function WorkspaceSettingsModal({ open, tenant, apiKey, onClose, onUpdated }: Props) {
  const [tier, setTier] = useState<ServiceTier>(tenant.service_tier);
  const [mode, setMode] = useState<WorkspaceMode>(tenant.workspace_mode);
  const [budget, setBudget] = useState(String(tenant.monthly_budget_usd));
  const [telegramChatId, setTelegramChatId] = useState(tenant.telegram_chat_id || "");
  const [telegramAllowedUserIds, setTelegramAllowedUserIds] = useState(
    (tenant.telegram_allowed_user_ids || []).join(", ")
  );
  const [byokProvider, setByokProvider] = useState("openai");
  const [byokSecret, setByokSecret] = useState("");
  const [voiceSamples, setVoiceSamples] = useState("");
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState<string | null>(null);

  if (!open) return null;

  async function saveSettings(e: React.FormEvent) {
    e.preventDefault();
    setSaving(true);
    setStatus(null);
    try {
      const updated = await api.updateTenantTier(
        tenant.tenant_id,
        {
          service_tier: tier,
          workspace_mode: mode,
          monthly_budget_usd: Number(budget) || tenant.monthly_budget_usd,
          telegram_chat_id: telegramChatId.trim() || null,
          telegram_allowed_user_ids: telegramAllowedUserIds
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean),
        },
        apiKey || undefined
      );
      onUpdated(updated);
      setStatus("Workspace settings saved.");
    } catch (err) {
      setStatus(err instanceof Error ? err.message : "Save failed");
    } finally {
      setSaving(false);
    }
  }

  async function saveByok() {
    if (!byokSecret.trim()) return;
    setSaving(true);
    setStatus(null);
    try {
      const updated = await api.upsertByokKeys(
        tenant.tenant_id,
        { [byokProvider]: byokSecret.trim() },
        apiKey || undefined
      );
      setByokSecret("");
      onUpdated(updated);
      setStatus(`Encrypted ${byokProvider} BYOK key stored.`);
    } catch (err) {
      setStatus(err instanceof Error ? err.message : "BYOK upload failed");
    } finally {
      setSaving(false);
    }
  }

  async function handleCalibrateVoice() {
    const samples = voiceSamples
      .split(/\n---\n|\n\n\n+/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (samples.length === 0) return;
    setSaving(true);
    setStatus(null);
    try {
      const res = await api.calibrateVoice(tenant.tenant_id, samples, apiKey || undefined);
      setVoiceSamples("");
      onUpdated({ ...tenant, style_dna: res.style_dna });
      setStatus("Brand voice calibrated and saved into workspace Style DNA.");
    } catch (err) {
      setStatus(err instanceof Error ? err.message : "Voice calibration failed");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm">
      <div className="w-full max-w-lg rounded-2xl border border-slate-800 bg-slate-900 p-6 shadow-2xl">
        <div className="mb-4 flex items-center justify-between">
          <h2 className="text-lg font-semibold text-white">Workspace Settings — {tenant.name}</h2>
          <button
            onClick={onClose}
            className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-800 hover:text-white"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        <form onSubmit={saveSettings} className="space-y-4 text-sm">
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="mb-1 block text-xs text-slate-400">Service Tier</label>
              <select
                value={tier}
                onChange={(e) => setTier(e.target.value as ServiceTier)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
              >
                <option value="LEAN">LEAN</option>
                <option value="PRO">PRO</option>
                <option value="STUDIO">STUDIO</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-xs text-slate-400">Workspace Mode</label>
              <select
                value={mode}
                onChange={(e) => setMode(e.target.value as WorkspaceMode)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
              >
                <option value="HITL_APPROVAL">HITL_APPROVAL</option>
                <option value="DRY_RUN">DRY_RUN</option>
                <option value="AUTO_PILOT">AUTO_PILOT</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-xs text-slate-400">Monthly Budget (USD)</label>
              <input
                type="number"
                step="0.5"
                value={budget}
                onChange={(e) => setBudget(e.target.value)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
              />
            </div>
            <div>
              <label className="mb-1 block text-xs text-slate-400">Telegram Chat ID</label>
              <input
                value={telegramChatId}
                onChange={(e) => setTelegramChatId(e.target.value)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
              />
            </div>
          </div>

          <div>
            <label className="mb-1 block text-xs text-slate-400">
              Allowed Telegram User IDs (comma-separated, required for approvals)
            </label>
            <input
              value={telegramAllowedUserIds}
              onChange={(e) => setTelegramAllowedUserIds(e.target.value)}
              placeholder="e.g. 5089360041"
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100"
            />
          </div>

          <button
            type="submit"
            disabled={saving}
            className="w-full rounded-lg bg-sky-500 py-2 text-xs font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
          >
            Save Tier & FinOps Settings
          </button>
        </form>

        <div className="mt-6 border-t border-slate-800 pt-4">
          <div className="mb-2 flex items-center justify-between">
            <span className="flex items-center gap-1.5 text-xs font-semibold text-slate-200">
              <KeyRound className="h-3.5 w-3.5 text-amber-400" />
              Encrypted BYOK Keys (AES-256-GCM)
            </span>
            <span className="text-[11px] text-slate-400">
              Configured:{" "}
              {tenant.configured_byok_providers.length
                ? tenant.configured_byok_providers.join(", ")
                : "none"}
            </span>
          </div>
          <div className="flex gap-2">
            <select
              value={byokProvider}
              onChange={(e) => setByokProvider(e.target.value)}
              className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-2 text-xs text-slate-100"
            >
              <option value="openai">openai</option>
              <option value="anthropic">anthropic</option>
              <option value="gemini">gemini</option>
              <option value="openrouter">openrouter</option>
              <option value="tavily">tavily</option>
              <option value="firecrawl">firecrawl</option>
              <option value="elevenlabs">elevenlabs</option>
              <option value="fal">fal</option>
              <option value="pexels">pexels</option>
            </select>
            <input
              type="password"
              value={byokSecret}
              onChange={(e) => setByokSecret(e.target.value)}
              placeholder="Paste API key..."
              className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-100"
            />
            <button
              type="button"
              onClick={saveByok}
              disabled={saving || !byokSecret.trim()}
              className="rounded-lg border border-amber-500/40 bg-amber-500/15 px-3 py-2 text-xs font-medium text-amber-300 hover:bg-amber-500/25 disabled:opacity-50"
            >
              Encrypt & Store
            </button>
          </div>
        </div>

        <div className="mt-5 border-t border-slate-800 pt-4">
          <div className="mb-1.5 flex items-center gap-1.5 text-xs font-semibold text-slate-200">
            <Sparkles className="h-3.5 w-3.5 text-violet-400" />
            Calibrate Brand Voice (Paste 2–5 top posts separated by ---)
          </div>
          <textarea
            rows={3}
            value={voiceSamples}
            onChange={(e) => setVoiceSamples(e.target.value)}
            placeholder={"Post 1...\n---\nPost 2..."}
            className="w-full rounded-lg border border-slate-700 bg-slate-950 p-2.5 text-xs text-slate-100"
          />
          <button
            type="button"
            disabled={saving || !voiceSamples.trim()}
            onClick={handleCalibrateVoice}
            className="mt-2 rounded-lg border border-violet-500/40 bg-violet-500/15 px-3 py-1.5 text-xs font-medium text-violet-200 hover:bg-violet-500/25 disabled:opacity-50"
          >
            Extract Tone & Habits into Style DNA
          </button>
        </div>

        {status && (
          <p className="mt-3 rounded-lg bg-slate-950 px-3 py-2 text-xs text-sky-300">{status}</p>
        )}
      </div>
    </div>
  );
}
