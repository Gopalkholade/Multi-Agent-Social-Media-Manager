"use client";

import { useEffect, useState } from "react";
import { Award, BarChart3, ExternalLink, MessageSquare, RefreshCw, RotateCcw, Send, Sparkles, TrendingUp } from "lucide-react";
import { api } from "@/lib/api";
import type {
  PostAnalysisItem,
  PublishedPostAnalytics,
  ReplyQueueItem,
  StrategyEvaluationReport,
  Tenant,
} from "@/lib/types";

interface Props {
  tenant: Tenant;
  apiKey: string;
}

export function AnalyticsInboxPanel({ tenant, apiKey }: Props) {
  const [posts, setPosts] = useState<PublishedPostAnalytics[]>([]);
  const [winners, setWinners] = useState<string[]>([]);
  const [replies, setReplies] = useState<ReplyQueueItem[]>([]);
  const [strategy, setStrategy] = useState<StrategyEvaluationReport | null>(null);
  const [evaluating, setEvaluating] = useState(false);
  const [reimplementingId, setReimplementingId] = useState<string | null>(null);
  const [draftReplies, setDraftReplies] = useState<Record<string, string>>({});
  const [msg, setMsg] = useState<string | null>(null);

  async function load() {
    try {
      const [analytics, queue, strat] = await Promise.all([
        api.getAnalytics(tenant.tenant_id, apiKey || undefined),
        api.listReplyQueue(tenant.tenant_id, apiKey || undefined),
        api.getStrategy(tenant.tenant_id, apiKey || undefined),
      ]);
      setPosts(analytics.published_posts);
      setWinners(analytics.outlier_winner_ids);
      setReplies(queue);
      setStrategy(strat);
      const map: Record<string, string> = {};
      for (const r of queue) {
        map[r.reply_id] = r.suggested_reply || "";
      }
      setDraftReplies(map);
    } catch {
      // handled cleanly
    }
  }

  async function handleEvaluateStrategy() {
    setEvaluating(true);
    setMsg(null);
    try {
      const report = await api.evaluateStrategy(tenant.tenant_id, apiKey || undefined);
      setStrategy(report);
      setMsg("Strategy evaluated and adaptive guidance saved for upcoming campaigns.");
    } catch (err) {
      setMsg(err instanceof Error ? err.message : "Failed to evaluate strategy");
    } finally {
      setEvaluating(false);
    }
  }

  async function handleReimplement(
    postId: string,
    mode: "auto" | "remix_winner" | "reimplement_underperformer"
  ) {
    setReimplementingId(postId);
    setMsg(null);
    try {
      const camp = await api.reimplementPost(tenant.tenant_id, postId, mode, false, apiKey || undefined);
      setMsg(camp.confirmation_message || `Created campaign ${camp.campaign_id} in Campaign Studio.`);
    } catch (err) {
      setMsg(err instanceof Error ? err.message : "Failed to re-implement post");
    } finally {
      setReimplementingId(null);
    }
  }

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tenant.tenant_id]);

  async function handleSendReply(replyId: string) {
    setMsg(null);
    try {
      await api.approveReply(replyId, draftReplies[replyId] || null, apiKey || undefined);
      setMsg("Reply sent via platform API.");
      await load();
    } catch (err) {
      setMsg(err instanceof Error ? err.message : "Failed to send reply");
    }
  }

  return (
    <div className="space-y-6">
      {/* KPI Summary */}
      <div className="grid grid-cols-2 gap-4 sm:grid-cols-4">
        <div className="rounded-2xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="text-xs text-slate-400">Published Posts</div>
          <div className="mt-1 text-2xl font-bold text-white">{posts.length}</div>
        </div>
        <div className="rounded-2xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="text-xs text-slate-400">Outlier Winners (&gt;1.5x)</div>
          <div className="mt-1 flex items-center gap-1.5 text-2xl font-bold text-amber-300">
            <Award className="h-5 w-5" />
            {winners.length}
          </div>
        </div>
        <div className="rounded-2xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="text-xs text-slate-400">Month Spend / Cap</div>
          <div className="mt-1 text-lg font-bold text-sky-300">
            ${tenant.current_month_spend_usd.toFixed(2)} / ${tenant.monthly_budget_usd.toFixed(2)}
          </div>
        </div>
        <div className="rounded-2xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="text-xs text-slate-400">Queued Replies</div>
          <div className="mt-1 text-2xl font-bold text-emerald-300">
            {replies.filter((r) => r.status === "QUEUED").length}
          </div>
        </div>
      </div>

      {/* Adaptive Strategy Evaluation & Adjustment */}
      <div className="rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <TrendingUp className="h-4 w-4 text-violet-400" />
            <h2 className="text-sm font-semibold text-white">
              Post Analysis, Strategy Eval &amp; Adaptive Playbook
            </h2>
          </div>
          <button
            type="button"
            disabled={evaluating}
            onClick={handleEvaluateStrategy}
            className="inline-flex items-center gap-1.5 rounded-lg border border-violet-500/40 bg-violet-500/15 px-3 py-1.5 text-xs font-semibold text-violet-200 hover:bg-violet-500/25 disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${evaluating ? "animate-spin" : ""}`} />
            {evaluating ? "Evaluating..." : "Run Eval & Adjust Strategy"}
          </button>
        </div>

        {strategy && (
          <div className="space-y-3 text-xs">
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
              <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-3">
                <div className="text-[11px] text-slate-400">Baseline Weighted Rate</div>
                <div className="mt-0.5 font-semibold text-slate-100">
                  {(strategy.adjusted_strategy.baseline_weighted_rate * 100).toFixed(2)}%
                </div>
              </div>
              <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-3">
                <div className="text-[11px] text-slate-400">Visual Image Lift</div>
                <div className="mt-0.5 font-semibold text-emerald-300">
                  {strategy.adjusted_strategy.visual_lift_multiplier.toFixed(2)}x
                </div>
              </div>
              <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-3">
                <div className="text-[11px] text-slate-400">Underperforming</div>
                <div className="mt-0.5 font-semibold text-rose-300">
                  {strategy.underperforming_count}
                </div>
              </div>
              <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-3">
                <div className="text-[11px] text-slate-400">Top Formats</div>
                <div className="mt-0.5 truncate font-semibold text-sky-300">
                  {strategy.adjusted_strategy.top_performing_formats.join(", ") || "Gathering data"}
                </div>
              </div>
            </div>

            <div className="rounded-xl border border-violet-500/25 bg-violet-950/20 p-3.5 text-slate-200">
              <div className="mb-1 flex items-center gap-1.5 font-semibold text-violet-200">
                <Sparkles className="h-3.5 w-3.5" />
                Active Adaptive Rules (Injected into Formatter &amp; Creator)
              </div>
              <p className="leading-relaxed text-slate-300">
                {strategy.adjusted_strategy.formatter_guidance}
              </p>
            </div>
          </div>
        )}
      </div>

      {/* Published Posts Analytics */}
      <div className="rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
        <div className="mb-3 flex items-center gap-2">
          <BarChart3 className="h-4 w-4 text-sky-400" />
          <h2 className="text-sm font-semibold text-white">Published Posts &amp; Feedback Loop</h2>
        </div>
        {posts.length === 0 ? (
          <p className="text-xs text-slate-500">No published posts recorded yet.</p>
        ) : (
          <div className="space-y-2.5">
            {posts.map((p) => {
              const m = p.metrics_72h || p.metrics_24h;
              const analysis: PostAnalysisItem | undefined = strategy?.post_analyses.find(
                (a) => a.post_id === p.post_id
              );
              return (
                <div
                  key={p.post_id}
                  className="rounded-xl border border-slate-800 bg-slate-950/60 p-3.5 text-xs"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="rounded bg-sky-500/15 px-2 py-0.5 font-semibold uppercase text-sky-300">
                        {p.platform}:{p.format_type}
                      </span>
                      {p.is_outlier_winner && (
                        <span className="rounded bg-amber-500/20 px-2 py-0.5 font-semibold text-amber-300">
                          Outlier Winner
                        </span>
                      )}
                      {analysis && analysis.performance_tier !== "NO_METRICS" && (
                        <span
                          className={`rounded px-2 py-0.5 text-[10px] font-semibold ${
                            analysis.performance_tier === "UNDERPERFORMING"
                              ? "bg-rose-500/20 text-rose-300"
                              : "bg-emerald-500/15 text-emerald-300"
                          }`}
                        >
                          {analysis.performance_tier}
                        </span>
                      )}
                      {p.external_post_id && (
                        <span className="font-mono text-[11px] text-slate-500">
                          {p.external_post_id}
                        </span>
                      )}
                      {p.post_url && (
                        <a
                          href={p.post_url}
                          target="_blank"
                          rel="noreferrer"
                          className="inline-flex items-center gap-1 rounded border border-slate-700 px-1.5 py-0.5 text-[10px] text-sky-300 hover:border-sky-500"
                        >
                          <ExternalLink className="h-2.5 w-2.5" />
                          Open Post
                        </a>
                      )}
                    </div>
                    <div className="flex items-center gap-2">
                      {m ? (
                        <div className="flex gap-3 text-[11px] text-slate-300">
                          <span>Imp: {m.impressions ?? 0}</span>
                          <span>React: {m.reactions ?? 0}</span>
                          <span>Comments: {m.comments ?? 0}</span>
                          <span>Shares: {m.shares ?? 0}</span>
                        </div>
                      ) : (
                        <span className="text-[11px] text-slate-500">Awaiting +24h/+72h sync</span>
                      )}
                      <button
                        type="button"
                        disabled={reimplementingId === p.post_id}
                        onClick={() =>
                          handleReimplement(
                            p.post_id,
                            p.is_outlier_winner ? "remix_winner" : "reimplement_underperformer"
                          )
                        }
                        className="inline-flex items-center gap-1 rounded-lg border border-sky-500/40 bg-sky-500/15 px-2.5 py-1 text-[11px] font-semibold text-sky-200 hover:bg-sky-500/25 disabled:opacity-50"
                      >
                        <RotateCcw className="h-3 w-3" />
                        {p.is_outlier_winner ? "Remix Winner" : "Re-implement"}
                      </button>
                    </div>
                  </div>
                  <p className="mt-2 line-clamp-2 text-slate-300">{p.published_copy}</p>
                  {analysis && analysis.diagnoses.length > 0 && (
                    <div className="mt-2 flex flex-wrap gap-1.5">
                      {analysis.diagnoses.map((d, idx) => (
                        <span
                          key={idx}
                          className="rounded border border-slate-700 bg-slate-900 px-2 py-0.5 text-[10px] text-slate-300"
                        >
                          {d}
                        </span>
                      ))}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* HITL Comment Reply Queue */}
      <div className="rounded-2xl border border-slate-800 bg-slate-900/70 p-5">
        <div className="mb-3 flex items-center gap-2">
          <MessageSquare className="h-4 w-4 text-emerald-400" />
          <h2 className="text-sm font-semibold text-white">HITL Comment Reply Queue</h2>
        </div>
        {msg && <p className="mb-3 rounded-lg bg-slate-950 px-3 py-2 text-xs text-sky-300">{msg}</p>}
        {replies.length === 0 ? (
          <p className="text-xs text-slate-500">No incoming questions queued.</p>
        ) : (
          <div className="space-y-3">
            {replies.map((r) => (
              <div
                key={r.reply_id}
                className="space-y-2 rounded-xl border border-slate-800 bg-slate-950/70 p-3.5 text-xs"
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <span className="font-semibold uppercase text-sky-300">
                      {r.platform} • {r.comment_id}
                    </span>
                    {r.comment_url && (
                      <a
                        href={r.comment_url}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex items-center gap-1 rounded border border-sky-500/40 bg-sky-500/10 px-2 py-0.5 text-[10px] font-medium text-sky-300 hover:bg-sky-500/20"
                      >
                        <ExternalLink className="h-2.5 w-2.5" />
                        Reply on {r.platform}
                      </a>
                    )}
                  </div>
                  <span className="rounded-full border border-slate-700 px-2 py-0.5 text-[10px] text-slate-300">
                    {r.status}
                  </span>
                </div>
                <p className="text-slate-300">"{r.comment_text}"</p>
                {r.status === "QUEUED" && (
                  <div className="flex gap-2">
                    <input
                      value={draftReplies[r.reply_id] || ""}
                      onChange={(e) =>
                        setDraftReplies((prev) => ({ ...prev, [r.reply_id]: e.target.value }))
                      }
                      className="flex-1 rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-slate-100"
                    />
                    <button
                      type="button"
                      onClick={() => handleSendReply(r.reply_id)}
                      className="inline-flex items-center gap-1 rounded-lg bg-emerald-500 px-3 py-1.5 font-semibold text-slate-950 hover:bg-emerald-400"
                    >
                      <Send className="h-3 w-3" />
                      Send Reply
                    </button>
                  </div>
                )}
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
