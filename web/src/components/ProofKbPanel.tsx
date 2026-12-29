"use client";

import { useEffect, useState } from "react";
import { BookOpen, ExternalLink, FileUp, Plus, Trash2 } from "lucide-react";
import { api } from "@/lib/api";
import type { ProofArtifact, Tenant } from "@/lib/types";

interface Props {
  tenant: Tenant;
  apiKey: string;
}

export function ProofKbPanel({ tenant, apiKey }: Props) {
  const [artifacts, setArtifacts] = useState<ProofArtifact[]>([]);
  const [title, setTitle] = useState("");
  const [artifactType, setArtifactType] = useState("benchmark_log");
  const [sourceUri, setSourceUri] = useState("");
  const [contentText, setContentText] = useState("");
  const [saving, setSaving] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);

  async function load() {
    try {
      const rows = await api.listProofArtifacts(tenant.tenant_id, apiKey || undefined);
      setArtifacts(rows);
    } catch {
      // handled cleanly
    }
  }

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tenant.tenant_id]);

  async function handleAdd(e: React.FormEvent) {
    e.preventDefault();
    if (!title.trim() || !contentText.trim()) return;
    setSaving(true);
    setMsg(null);
    try {
      await api.createProofArtifact(
        tenant.tenant_id,
        {
          title: title.trim(),
          artifact_type: artifactType,
          source_uri: sourceUri.trim() || undefined,
          content_text: contentText.trim(),
        },
        apiKey || undefined
      );
      setTitle("");
      setSourceUri("");
      setContentText("");
      setMsg("Proof artifact indexed into pgvector.");
      await load();
    } catch (err) {
      setMsg(err instanceof Error ? err.message : "Failed to add proof artifact");
    } finally {
      setSaving(false);
    }
  }

  async function handleFileUpload(e: React.ChangeEvent<HTMLInputElement>) {
    const files = e.target.files;
    if (!files || files.length === 0) return;
    setSaving(true);
    setMsg(null);
    try {
      let uploadedCount = 0;
      for (const file of Array.from(files)) {
        await api.uploadProofArtifact(
          tenant.tenant_id,
          file,
          {
            title: files.length === 1 && title.trim() ? title.trim() : undefined,
            artifact_type: artifactType,
            source_uri: sourceUri.trim() || undefined,
          },
          apiKey || undefined
        );
        uploadedCount += 1;
      }
      if (files.length === 1 && title.trim()) setTitle("");
      setMsg(`Uploaded & indexed ${uploadedCount} study document(s) into pgvector.`);
      await load();
    } catch (err) {
      setMsg(err instanceof Error ? err.message : "Failed to upload study document");
    } finally {
      setSaving(false);
      e.target.value = "";
    }
  }

  async function handleDelete(artifactId: string) {
    setMsg(null);
    try {
      await api.deleteProofArtifact(tenant.tenant_id, artifactId, apiKey || undefined);
      setArtifacts((prev) => prev.filter((item) => item.artifact_id !== artifactId));
      setMsg("Proof artifact removed.");
    } catch (err) {
      setMsg(err instanceof Error ? err.message : "Failed to delete proof artifact");
    }
  }

  return (
    <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
      <div className="space-y-3 lg:col-span-7">
        <div className="flex items-center gap-2">
          <BookOpen className="h-4 w-4 text-sky-400" />
          <h2 className="text-sm font-semibold text-white">
            Verified Proof Knowledge Base ({artifacts.length})
          </h2>
        </div>
        {artifacts.length === 0 && (
          <div className="rounded-2xl border border-dashed border-slate-800 p-6 text-center text-xs text-slate-500">
            No proof artifacts uploaded yet.
          </div>
        )}
        <div className="space-y-2.5">
          {artifacts.map((art) => (
            <div
              key={art.artifact_id}
              className="rounded-xl border border-slate-800 bg-slate-900/70 p-4"
            >
              <div className="flex items-start justify-between gap-2">
                <div>
                  <span className="mr-2 rounded bg-sky-500/15 px-2 py-0.5 text-[10px] font-semibold uppercase text-sky-300">
                    {art.artifact_type}
                  </span>
                  <span className="text-xs font-semibold text-white">{art.title}</span>
                </div>
                <div className="flex items-center gap-2">
                  {art.source_uri && (
                    <a
                      href={art.source_uri}
                      target="_blank"
                      rel="noreferrer"
                      title={art.source_uri}
                      className="text-sky-400 hover:text-sky-300"
                    >
                      <ExternalLink className="h-3.5 w-3.5" />
                    </a>
                  )}
                  <button
                    type="button"
                    title="Delete proof artifact"
                    onClick={() => handleDelete(art.artifact_id)}
                    className="rounded p-1 text-slate-500 hover:bg-rose-500/20 hover:text-rose-300"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
              <p className="mt-2 text-xs leading-relaxed text-slate-300">{art.content_text}</p>
            </div>
          ))}
        </div>
      </div>

      <form
        onSubmit={handleAdd}
        className="h-fit space-y-4 rounded-2xl border border-slate-800 bg-slate-900/70 p-5 lg:col-span-5"
      >
        <div className="flex items-center gap-2">
          <Plus className="h-4 w-4 text-sky-400" />
          <h3 className="text-sm font-semibold text-white">Index Proof Artifact</h3>
        </div>
        <p className="text-xs text-slate-400">
          Zero-Proof = Zero-Claim: Agents retrieve these via pgvector to substantiate every metric
          and claim.
        </p>

        <div className="rounded-xl border border-dashed border-sky-500/40 bg-sky-950/15 p-3.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <div className="flex items-center gap-1.5 text-xs font-semibold text-sky-200">
                <FileUp className="h-3.5 w-3.5 text-sky-400" />
                Upload Study Document(s)
              </div>
              <p className="mt-0.5 text-[11px] text-slate-400">
                Supports .pdf, .docx, .txt, .md, .csv, .json (up to 10 MB)
              </p>
            </div>
            <label className="cursor-pointer rounded-lg bg-sky-500/20 px-3 py-1.5 text-[11px] font-semibold text-sky-200 ring-1 ring-sky-500/40 hover:bg-sky-500/30">
              {saving ? "Uploading..." : "Choose File(s)"}
              <input
                type="file"
                multiple
                disabled={saving}
                accept=".pdf,.docx,.txt,.md,.markdown,.csv,.tsv,.json,.log,.yaml,.yml"
                onChange={handleFileUpload}
                className="hidden"
              />
            </label>
          </div>
        </div>

        <div>
          <label className="mb-1 block text-xs text-slate-300">Or Paste Verified Text — Title</label>
          <input
            required
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            placeholder="e.g. Q4 Postgres HNSW Benchmark"
            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-100"
          />
        </div>

        <div className="grid grid-cols-2 gap-3">
          <div>
            <label className="mb-1 block text-xs text-slate-300">Artifact Type</label>
            <select
              value={artifactType}
              onChange={(e) => setArtifactType(e.target.value)}
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-100"
            >
              <option value="benchmark_log">benchmark_log</option>
              <option value="document">document</option>
              <option value="url">url</option>
              <option value="credential_doc">credential_doc</option>
            </select>
          </div>
          <div>
            <label className="mb-1 block text-xs text-slate-300">Source URL (optional)</label>
            <input
              value={sourceUri}
              onChange={(e) => setSourceUri(e.target.value)}
              placeholder="https://..."
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-100"
            />
          </div>
        </div>

        <div>
          <label className="mb-1 block text-xs text-slate-300">Verified Fact / Content</label>
          <textarea
            required
            rows={4}
            value={contentText}
            onChange={(e) => setContentText(e.target.value)}
            placeholder="Include exact metrics, configs, sample sizes, or customer outcomes..."
            className="w-full rounded-lg border border-slate-700 bg-slate-950 p-3 text-xs text-slate-100"
          />
        </div>

        {msg && <p className="rounded-lg bg-slate-950 px-3 py-2 text-xs text-sky-300">{msg}</p>}

        <button
          type="submit"
          disabled={saving}
          className="w-full rounded-xl bg-sky-500 py-2 text-xs font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
        >
          {saving ? "Indexing..." : "Add to Proof KB"}
        </button>
      </form>
    </div>
  );
}
