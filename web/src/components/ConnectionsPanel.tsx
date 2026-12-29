"use client";

import { useEffect, useState } from "react";
import { ExternalLink, Link2, Shield } from "lucide-react";
import { api } from "@/lib/api";
import type { OAuthAccount, Tenant } from "@/lib/types";

interface Props {
  tenant: Tenant;
  apiKey: string;
}

export function ConnectionsPanel({ tenant, apiKey }: Props) {
  const [accounts, setAccounts] = useState<OAuthAccount[]>([]);
  const [platform, setPlatform] = useState("facebook");
  const [accountId, setAccountId] = useState("");
  const [accessToken, setAccessToken] = useState("");
  const [refreshToken, setRefreshToken] = useState("");
  const [expiresAt, setExpiresAt] = useState("");
  const [saving, setSaving] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);

  async function load() {
    try {
      const rows = await api.listOAuth(tenant.tenant_id, apiKey || undefined);
      setAccounts(rows);
    } catch {
      // handled cleanly
    }
  }

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tenant.tenant_id]);

  async function handleBrowserOAuth(plat: string) {
    setMsg(null);
    try {
      const res = await api.getOAuthAuthorizeUrl(tenant.tenant_id, plat, apiKey || undefined);
      window.open(res.authorize_url, "_blank", "noopener,noreferrer");
    } catch (err) {
      setMsg(err instanceof Error ? err.message : `OAuth redirect failed for ${plat}`);
    }
  }

  async function handleConnect(e: React.FormEvent) {
    e.preventDefault();
    if (!accountId.trim() || !accessToken.trim()) return;
    setSaving(true);
    setMsg(null);
    try {
      await api.upsertOAuth(
        tenant.tenant_id,
        {
          platform,
          platform_account_id: accountId.trim(),
          access_token: accessToken.trim(),
          refresh_token: refreshToken.trim() || undefined,
          expires_at: expiresAt ? new Date(expiresAt).toISOString() : undefined,
        },
        apiKey || undefined
      );
      setAccountId("");
      setAccessToken("");
      setRefreshToken("");
      setMsg(`Encrypted & connected ${platform} account.`);
      await load();
    } catch (err) {
      setMsg(err instanceof Error ? err.message : "Failed to save token");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
      <div className="space-y-3 lg:col-span-5">
        <h2 className="text-sm font-semibold text-white">Connected Social Accounts</h2>
        {accounts.length === 0 && (
          <div className="rounded-2xl border border-dashed border-slate-800 p-6 text-center text-xs text-slate-500">
            No OAuth tokens connected for {tenant.name} yet.
          </div>
        )}
        {accounts.map((acc) => (
          <div
            key={acc.id}
            className="flex items-center justify-between rounded-xl border border-slate-800 bg-slate-900/70 p-4"
          >
            <div>
              <div className="flex items-center gap-2">
                <span className="text-xs font-semibold uppercase text-sky-300">
                  {acc.platform}
                </span>
                <span
                  className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
                    acc.status === "ACTIVE"
                      ? "bg-emerald-500/15 text-emerald-300"
                      : "bg-amber-500/15 text-amber-300"
                  }`}
                >
                  {acc.status}
                </span>
              </div>
              <p className="mt-1 font-mono text-xs text-slate-300">{acc.platform_account_id}</p>
              {acc.expires_at && (
                <p className="mt-0.5 text-[11px] text-slate-500">
                  Expires: {new Date(acc.expires_at).toLocaleString()}
                </p>
              )}
            </div>
            <Shield className="h-4 w-4 text-emerald-400/70" />
          </div>
        ))}
      </div>

      <form
        onSubmit={handleConnect}
        className="space-y-4 rounded-2xl border border-slate-800 bg-slate-900/70 p-5 lg:col-span-7"
      >
        <div className="flex items-center gap-2">
          <Link2 className="h-4 w-4 text-sky-400" />
          <h3 className="text-sm font-semibold text-white">Connect / Rotate OAuth Token</h3>
        </div>
        <p className="text-xs text-slate-400">
          Tokens are encrypted at rest with AES-256-GCM. Daily cron alerts Telegram 48h prior to
          expiry.
        </p>

        <div className="flex flex-wrap items-center gap-2 rounded-xl border border-slate-800 bg-slate-950/60 p-3">
          <span className="text-[11px] font-medium text-slate-400">1-Click Browser OAuth:</span>
          {(["linkedin", "facebook", "x"] as const).map((p) => (
            <button
              key={p}
              type="button"
              onClick={() => handleBrowserOAuth(p)}
              className="inline-flex items-center gap-1 rounded-lg border border-sky-500/40 bg-sky-500/15 px-2.5 py-1 text-[11px] font-semibold uppercase text-sky-200 hover:bg-sky-500/25"
            >
              <ExternalLink className="h-3 w-3" />
              Connect {p}
            </button>
          ))}
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div>
            <label className="mb-1 block text-xs text-slate-300">Platform</label>
            <select
              value={platform}
              onChange={(e) => setPlatform(e.target.value)}
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-100"
            >
              <option value="facebook">Facebook Page</option>
              <option value="linkedin">LinkedIn</option>
              <option value="x">X (Twitter)</option>
            </select>
          </div>
          <div>
            <label className="mb-1 block text-xs text-slate-300">
              Account ID / Page ID / LinkedIn URN
            </label>
            <input
              required
              value={accountId}
              onChange={(e) => setAccountId(e.target.value)}
              placeholder="e.g. 123456789 or urn:li:person:abc"
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-100"
            />
          </div>
        </div>

        <div>
          <label className="mb-1 block text-xs text-slate-300">Access Token</label>
          <input
            required
            type="password"
            value={accessToken}
            onChange={(e) => setAccessToken(e.target.value)}
            placeholder="Paste OAuth access token..."
            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-100"
          />
        </div>

        <div className="flex flex-wrap items-center gap-2 rounded-xl border border-slate-800 bg-slate-950/60 p-3">
          <span className="text-[11px] font-medium text-slate-400">1-Click Browser OAuth:</span>
          {(["linkedin", "facebook", "x"] as const).map((p) => (
            <button
              key={p}
              type="button"
              onClick={() => handleBrowserOAuth(p)}
              className="inline-flex items-center gap-1 rounded-lg border border-sky-500/40 bg-sky-500/15 px-2.5 py-1 text-[11px] font-semibold uppercase text-sky-200 hover:bg-sky-500/25"
            >
              <ExternalLink className="h-3 w-3" />
              Connect {p}
            </button>
          ))}
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div>
            <label className="mb-1 block text-xs text-slate-300">Refresh Token (optional)</label>
            <input
              type="password"
              value={refreshToken}
              onChange={(e) => setRefreshToken(e.target.value)}
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-100"
            />
          </div>
          <div>
            <label className="mb-1 block text-xs text-slate-300">Expires At (optional)</label>
            <input
              type="datetime-local"
              value={expiresAt}
              onChange={(e) => setExpiresAt(e.target.value)}
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-100"
            />
          </div>
        </div>

        {msg && (
          <p className="rounded-lg bg-slate-950 px-3 py-2 text-xs text-sky-300">{msg}</p>
        )}

        <button
          type="submit"
          disabled={saving}
          className="rounded-xl bg-sky-500 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
        >
          {saving ? "Encrypting..." : "Encrypt & Save Connection"}
        </button>
      </form>
    </div>
  );
}
