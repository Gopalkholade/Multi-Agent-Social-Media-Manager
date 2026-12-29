"use client";

import { useState } from "react";
import { X } from "lucide-react";
import { api } from "@/lib/api";
import type { ServiceTier, Tenant, WorkspaceMode } from "@/lib/types";

interface Props {
  open: boolean;
  apiKey: string;
  onClose: () => void;
  onCreated: (tenant: Tenant) => void;
}

export function TenantWizardModal({ open, apiKey, onClose, onCreated }: Props) {
  const [name, setName] = useState("");
  const [archetype, setArchetype] = useState("solo_creator");
  const [vertical, setVertical] = useState("tech");
  const [serviceTier, setServiceTier] = useState<ServiceTier>("LEAN");
  const [workspaceMode, setWorkspaceMode] = useState<WorkspaceMode>("HITL_APPROVAL");
  const [jurisdiction, setJurisdiction] = useState("IN");
  const [regulatedVertical, setRegulatedVertical] = useState("tech");
  const [isVerified, setIsVerified] = useState(false);
  const [licenseNo, setLicenseNo] = useState("");
  const [samples, setSamples] = useState("Direct, empirical engineering notes with real benchmarks.");
  const [forbidden, setForbidden] = useState("game-changer, delve into");
  const [budget, setBudget] = useState("5.00");
  const [telegramChatId, setTelegramChatId] = useState("");
  const [telegramAllowedUserIds, setTelegramAllowedUserIds] = useState("");
  const [useLocalOllama, setUseLocalOllama] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (!open) return null;

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!name.trim()) return;
    setSubmitting(true);
    setError(null);
    try {
      const tierConfig = useLocalOllama
        ? {
            llm_routing: {
              auditor: "ollama/qwen2.5:3b",
              moderator: "ollama/qwen2.5:3b",
              researcher: "ollama/qwen2.5:3b",
              formatter: "ollama/qwen2.5:3b",
              creator: "ollama/qwen2.5:3b",
              legal_checker: "ollama/qwen2.5:3b",
              penalizer: "ollama/qwen2.5:3b",
            },
          }
        : {};

      const created = await api.createTenant(
        {
          name: name.trim(),
          service_tier: serviceTier,
          workspace_mode: workspaceMode,
          tier_config: tierConfig,
          domain_profile: { archetype, vertical },
          style_dna: {
            few_shot_samples: samples
              .split("\n")
              .map((s) => s.trim())
              .filter(Boolean),
            forbidden_phrases: forbidden
              .split(",")
              .map((s) => s.trim())
              .filter(Boolean),
          },
          compliance_profile: {
            jurisdiction,
            regulated_vertical: regulatedVertical,
            verified_credentials: {
              is_verified: isVerified,
              license_number: licenseNo.trim() || null,
            },
          },
          monthly_budget_usd: Number(budget) || 5.0,
          telegram_chat_id: telegramChatId.trim() || null,
          telegram_allowed_user_ids: telegramAllowedUserIds
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean),
        },
        apiKey || undefined
      );
      onCreated(created);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create workspace");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm">
      <div className="max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-2xl border border-slate-800 bg-slate-900 p-6 shadow-2xl">
        <div className="mb-4 flex items-center justify-between">
          <div>
            <h2 className="text-lg font-semibold text-white">New Tenant Workspace</h2>
            <p className="text-xs text-slate-400">
              Isolated Style DNA, FinOps budget, regulatory gates & OAuth vault.
            </p>
          </div>
          <button
            onClick={onClose}
            className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-800 hover:text-white"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="space-y-4 text-sm">
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div>
              <label className="mb-1 block text-xs font-medium text-slate-300">Workspace Name</label>
              <input
                required
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="e.g. Founder Studio"
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100 outline-none focus:border-sky-500"
              />
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium text-slate-300">Archetype</label>
              <select
                value={archetype}
                onChange={(e) => setArchetype(e.target.value)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100 outline-none focus:border-sky-500"
              >
                <option value="solo_creator">Solo Creator ("I")</option>
                <option value="b2b_saas">B2B SaaS ("We")</option>
                <option value="b2c_local">B2C Local</option>
                <option value="media_curator">Media Curator</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium text-slate-300">Service Tier</label>
              <select
                value={serviceTier}
                onChange={(e) => setServiceTier(e.target.value as ServiceTier)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100 outline-none focus:border-sky-500"
              >
                <option value="LEAN">LEAN ($0–$5/mo)</option>
                <option value="PRO">PRO (Frontier LLMs + Flux + ElevenLabs)</option>
                <option value="STUDIO">STUDIO (Firecrawl + Generative Video)</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium text-slate-300">Workspace Mode</label>
              <select
                value={workspaceMode}
                onChange={(e) => setWorkspaceMode(e.target.value as WorkspaceMode)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100 outline-none focus:border-sky-500"
              >
                <option value="HITL_APPROVAL">HITL_APPROVAL (Pause for Review)</option>
                <option value="DRY_RUN">DRY_RUN (Simulate Only)</option>
                <option value="AUTO_PILOT">AUTO_PILOT (Auto-Publish)</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium text-slate-300">
                Jurisdiction & Vertical
              </label>
              <div className="flex gap-2">
                <input
                  value={jurisdiction}
                  onChange={(e) => setJurisdiction(e.target.value)}
                  className="w-20 rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100 outline-none focus:border-sky-500"
                  placeholder="IN"
                />
                <select
                  value={regulatedVertical}
                  onChange={(e) => {
                    setRegulatedVertical(e.target.value);
                    setVertical(e.target.value);
                  }}
                  className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100 outline-none focus:border-sky-500"
                >
                  <option value="tech">tech (Unregulated)</option>
                  <option value="finance">finance (SEBI Gate)</option>
                  <option value="healthcare">healthcare (NMC Gate)</option>
                  <option value="legal">legal (Bar/ICAI Gate)</option>
                </select>
              </div>
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium text-slate-300">
                Monthly Budget (USD) & Telegram Chat ID
              </label>
              <div className="flex gap-2">
                <input
                  type="number"
                  step="0.5"
                  value={budget}
                  onChange={(e) => setBudget(e.target.value)}
                  className="w-24 rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100 outline-none focus:border-sky-500"
                />
                <input
                  value={telegramChatId}
                  onChange={(e) => setTelegramChatId(e.target.value)}
                  placeholder="Telegram chat_id (optional)"
                  className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100 outline-none focus:border-sky-500"
                />
              </div>
              <input
                value={telegramAllowedUserIds}
                onChange={(e) => setTelegramAllowedUserIds(e.target.value)}
                placeholder="Allowed Telegram user_ids (comma-separated, required for button approval)"
                className="mt-2 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-100 outline-none focus:border-sky-500"
              />
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-4 rounded-xl border border-slate-800 bg-slate-950/60 p-3">
            <label className="flex items-center gap-2 text-xs text-slate-300">
              <input
                type="checkbox"
                checked={isVerified}
                onChange={(e) => setIsVerified(e.target.checked)}
                className="rounded border-slate-700 bg-slate-900"
              />
              Verified Professional Credentials
            </label>
            {isVerified && (
              <input
                value={licenseNo}
                onChange={(e) => setLicenseNo(e.target.value)}
                placeholder="SEBI / NMC / ICAI Reg No."
                className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-slate-100 outline-none focus:border-sky-500"
              />
            )}
            <label className="flex items-center gap-2 text-xs text-slate-300">
              <input
                type="checkbox"
                checked={useLocalOllama}
                onChange={(e) => setUseLocalOllama(e.target.checked)}
                className="rounded border-slate-700 bg-slate-900"
              />
              Route all 7 agents to local Ollama (`qwen2.5:3b`)
            </label>
          </div>

          <div>
            <label className="mb-1 block text-xs font-medium text-slate-300">
              Style DNA Few-Shot Samples (one per line)
            </label>
            <textarea
              rows={2}
              value={samples}
              onChange={(e) => setSamples(e.target.value)}
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100 outline-none focus:border-sky-500"
            />
          </div>

          <div>
            <label className="mb-1 block text-xs font-medium text-slate-300">
              Forbidden Phrases (comma-separated)
            </label>
            <input
              value={forbidden}
              onChange={(e) => setForbidden(e.target.value)}
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-slate-100 outline-none focus:border-sky-500"
            />
          </div>

          {error && (
            <p className="rounded-lg border border-rose-500/40 bg-rose-950/40 px-3 py-2 text-xs text-rose-300">
              {error}
            </p>
          )}

          <div className="flex justify-end gap-2 pt-2">
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border border-slate-700 px-4 py-2 text-xs font-medium text-slate-300 hover:bg-slate-800"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={submitting}
              className="rounded-lg bg-sky-500 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
            >
              {submitting ? "Creating..." : "Create Workspace"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
