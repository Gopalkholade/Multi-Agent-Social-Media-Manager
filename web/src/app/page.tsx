"use client";

import { useEffect, useState } from "react";
import {
  BarChart3,
  BookOpen,
  Bot,
  KeyRound,
  Link2,
  Plus,
  Settings,
  Sparkles,
} from "lucide-react";
import { AnalyticsInboxPanel } from "@/components/AnalyticsInboxPanel";
import { CampaignStudio } from "@/components/CampaignStudio";
import { ConnectionsPanel } from "@/components/ConnectionsPanel";
import { ProofKbPanel } from "@/components/ProofKbPanel";
import { TenantWizardModal } from "@/components/TenantWizardModal";
import { WorkspaceSettingsModal } from "@/components/WorkspaceSettingsModal";
import { api } from "@/lib/api";
import type { Tenant } from "@/lib/types";

type TabId = "campaigns" | "connections" | "proof" | "analytics";

export default function DashboardPage() {
  const [tenants, setTenants] = useState<Tenant[]>([]);
  const [selectedTenantId, setSelectedTenantId] = useState<string>("");
  const [activeTab, setActiveTab] = useState<TabId>("campaigns");
  const [apiKey, setApiKey] = useState<string>("");
  const [wizardOpen, setWizardOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [backendStatus, setBackendStatus] = useState<"checking" | "online" | "offline">("checking");
  const [error, setError] = useState<string | null>(null);

  async function loadTenants() {
    try {
      await api.health();
      setBackendStatus("online");
      const list = await api.listTenants(apiKey || undefined);
      setTenants(list);
      if (list.length > 0 && !list.some((t) => t.tenant_id === selectedTenantId)) {
        setSelectedTenantId(list[0].tenant_id);
      }
      setError(null);
    } catch (err) {
      setBackendStatus("offline");
      setError(err instanceof Error ? err.message : "Could not reach backend API");
    }
  }

  useEffect(() => {
    const saved = window.localStorage.getItem("social_agent_api_key") || "";
    if (saved) setApiKey(saved);
  }, []);

  useEffect(() => {
    loadTenants();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [apiKey]);

  const activeTenant = tenants.find((t) => t.tenant_id === selectedTenantId) ?? null;

  return (
    <div className="min-h-screen bg-[#090d16] text-slate-100">
      {/* Top Navigation */}
      <header className="sticky top-0 z-30 border-b border-slate-800/80 bg-[#090d16]/90 backdrop-blur-md">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3 px-4 py-3 sm:px-6">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-sky-500/15 text-sky-400 ring-1 ring-sky-500/30">
              <Bot className="h-5 w-5" />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h1 className="text-sm font-bold tracking-tight text-white">
                  Social Agent Studio
                </h1>
                <span
                  className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-medium ${
                    backendStatus === "online"
                      ? "bg-emerald-500/15 text-emerald-300"
                      : "bg-rose-500/15 text-rose-300"
                  }`}
                >
                  <span className="h-1.5 w-1.5 rounded-full bg-current" />
                  {backendStatus}
                </span>
              </div>
              <p className="text-[11px] text-slate-400">
                Multi-Tenant Editorial & Social Automation Control Plane
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <div className="flex items-center gap-1.5 rounded-xl border border-slate-800 bg-slate-900 px-2.5 py-1.5">
              <KeyRound className="h-3.5 w-3.5 text-slate-500" />
              <input
                type="password"
                value={apiKey}
                onChange={(e) => {
                  const val = e.target.value;
                  setApiKey(val);
                  window.localStorage.setItem("social_agent_api_key", val);
                }}
                placeholder="API key"
                className="w-28 bg-transparent text-xs text-slate-200 placeholder-slate-500 outline-none"
              />
            </div>

            {tenants.length > 0 && (
              <select
                value={selectedTenantId}
                onChange={(e) => setSelectedTenantId(e.target.value)}
                className="rounded-xl border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-100 outline-none focus:border-sky-500"
              >
                {tenants.map((t) => (
                  <option key={t.tenant_id} value={t.tenant_id}>
                    {t.name} ({t.service_tier} • {t.workspace_mode})
                  </option>
                ))}
              </select>
            )}

            {activeTenant && (
              <button
                type="button"
                onClick={() => setSettingsOpen(true)}
                className="inline-flex items-center gap-1.5 rounded-xl border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-800"
              >
                <Settings className="h-3.5 w-3.5" />
                Tier & BYOK
              </button>
            )}

            <button
              type="button"
              onClick={() => setWizardOpen(true)}
              className="inline-flex items-center gap-1.5 rounded-xl bg-sky-500 px-3 py-1.5 text-xs font-semibold text-slate-950 hover:bg-sky-400"
            >
              <Plus className="h-3.5 w-3.5" />
              New Workspace
            </button>
          </div>
        </div>

        {/* Tab Bar */}
        <div className="mx-auto flex max-w-7xl gap-1 px-4 sm:px-6">
          {[
            { id: "campaigns", label: "Campaign Studio", icon: Sparkles },
            { id: "connections", label: "Social Accounts", icon: Link2 },
            { id: "proof", label: "Proof KB", icon: BookOpen },
            { id: "analytics", label: "Analytics & Inbox", icon: BarChart3 },
          ].map((tab) => {
            const Icon = tab.icon;
            const active = activeTab === tab.id;
            return (
              <button
                key={tab.id}
                onClick={() => setActiveTab(tab.id as TabId)}
                className={`inline-flex items-center gap-1.5 border-b-2 px-3 py-2.5 text-xs font-medium transition ${
                  active
                    ? "border-sky-400 text-sky-300"
                    : "border-transparent text-slate-400 hover:text-slate-200"
                }`}
              >
                <Icon className="h-3.5 w-3.5" />
                {tab.label}
              </button>
            );
          })}
        </div>
      </header>

      {/* Main Content */}
      <main className="mx-auto max-w-7xl px-4 py-6 sm:px-6">
        {error && (
          <div className="mb-4 rounded-xl border border-rose-500/40 bg-rose-950/30 px-4 py-3 text-xs text-rose-200">
            Backend connection issue: {error}
          </div>
        )}

        {!activeTenant ? (
          <div className="rounded-2xl border border-dashed border-slate-800 bg-slate-900/40 p-12 text-center">
            <h2 className="text-base font-semibold text-white">No Tenant Workspace Selected</h2>
            <p className="mt-1 text-xs text-slate-400">
              Create your first tenant workspace to configure Style DNA, Indian regulatory gates,
              and social OAuth accounts.
            </p>
            <button
              onClick={() => setWizardOpen(true)}
              className="mt-4 inline-flex items-center gap-1.5 rounded-xl bg-sky-500 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-sky-400"
            >
              <Plus className="h-4 w-4" />
              Create Workspace
            </button>
          </div>
        ) : (
          <>
            {activeTab === "campaigns" && (
              <CampaignStudio
                tenant={activeTenant}
                apiKey={apiKey}
                onTenantRefresh={loadTenants}
              />
            )}
            {activeTab === "connections" && (
              <ConnectionsPanel tenant={activeTenant} apiKey={apiKey} />
            )}
            {activeTab === "proof" && <ProofKbPanel tenant={activeTenant} apiKey={apiKey} />}
            {activeTab === "analytics" && (
              <AnalyticsInboxPanel tenant={activeTenant} apiKey={apiKey} />
            )}
          </>
        )}
      </main>

      <TenantWizardModal
        open={wizardOpen}
        apiKey={apiKey}
        onClose={() => setWizardOpen(false)}
        onCreated={(created) => {
          setTenants((prev) => [...prev, created]);
          setSelectedTenantId(created.tenant_id);
        }}
      />

      {activeTenant && (
        <WorkspaceSettingsModal
          open={settingsOpen}
          tenant={activeTenant}
          apiKey={apiKey}
          onClose={() => setSettingsOpen(false)}
          onUpdated={(updated) => {
            setTenants((prev) =>
              prev.map((t) => (t.tenant_id === updated.tenant_id ? updated : t))
            );
          }}
        />
      )}
    </div>
  );
}
