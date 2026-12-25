import { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  Activity,
  AlertTriangle,
  ArrowUpRight,
  CheckCircle2,
  Clock3,
  PackageX,
  RefreshCw,
  Undo2,
} from 'lucide-react';
import { opsApi } from '../api/opsClient.js';
import { KpiCard } from '../components/KpiCard.jsx';
import {
  DashboardSkeleton,
  EmptyState,
  ErrorState,
  LoadingState,
} from '../components/StateViews.jsx';
import { formatReasonLabel } from '../components/StatusBadge.jsx';

const POLL_INTERVAL_MS = 4000;
const MAX_POLL_ATTEMPTS = 45;

function formatUpdatedAt(iso) {
  if (!iso) return 'Not yet synced';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}

function RescueGauge({ rate, rescued, total }) {
  const pct = Math.max(0, Math.min(100, rate * 100));
  const radius = 64;
  const circumference = Math.PI * radius;
  const offset = circumference - (pct / 100) * circumference;

  return (
    <div className="flex flex-col items-center">
      <svg
        viewBox="0 0 160 96"
        className="w-full max-w-[210px] overflow-visible"
        aria-label={`Rescue rate ${pct.toFixed(1)} percent`}
      >
        <path
          d="M 16 84 A 64 64 0 0 1 144 84"
          fill="none"
          stroke="#e7ecea"
          strokeWidth="14"
          strokeLinecap="round"
        />
        <path
          d="M 16 84 A 64 64 0 0 1 144 84"
          fill="none"
          stroke="#0f766e"
          strokeWidth="14"
          strokeLinecap="round"
          strokeDasharray={circumference}
          strokeDashoffset={offset}
        />
        <text
          x="80"
          y="64"
          textAnchor="middle"
          className="fill-slate-900 text-[24px] font-semibold tabular-nums"
        >
          {pct.toFixed(1)}%
        </text>
        <text
          x="80"
          y="83"
          textAnchor="middle"
          className="fill-slate-400 text-[10.5px] font-medium"
        >
          {rescued} of {total} rescued
        </text>
      </svg>
    </div>
  );
}

export function DashboardPage() {
  const [metrics, setMetrics] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [pollExhausted, setPollExhausted] = useState(false);

  const pollTimerRef = useRef(null);
  const pollCountRef = useRef(0);
  const mountedRef = useRef(true);

  const clearPollTimer = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  const loadMetrics = useCallback(
    async ({ forceRefresh = false, isPoll = false } = {}) => {
      if (!isPoll) {
        clearPollTimer();
        pollCountRef.current = 0;
        setPollExhausted(false);
        setLoading(true);
        setError(null);
      }

      try {
        const data = await opsApi.getMetrics(forceRefresh);
        if (!mountedRef.current) return;
        setMetrics(data);
        setError(null);

        if (data.refreshing) {
          if (pollCountRef.current < MAX_POLL_ATTEMPTS) {
            pollCountRef.current += 1;
            pollTimerRef.current = window.setTimeout(() => {
              void loadMetrics({ forceRefresh: false, isPoll: true });
            }, POLL_INTERVAL_MS);
          } else {
            setPollExhausted(true);
          }
        } else {
          pollCountRef.current = 0;
        }
      } catch (err) {
        if (!mountedRef.current) return;
        clearPollTimer();
        setError(err);
      } finally {
        if (mountedRef.current && !isPoll) {
          setLoading(false);
        }
      }
    },
    [clearPollTimer],
  );

  useEffect(() => {
    mountedRef.current = true;
    void loadMetrics();
    return () => {
      mountedRef.current = false;
      clearPollTimer();
    };
  }, [loadMetrics, clearPollTimer]);

  const hasAvailableMetrics = Boolean(metrics && metrics.metrics_available);
  const isInitialColdRefresh = Boolean(
    metrics && !metrics.metrics_available && metrics.refreshing && error === null,
  );
  const isColdRefreshFailed = Boolean(
    metrics && !metrics.metrics_available && !metrics.refreshing && metrics.refresh_failed,
  );

  let statusPill = null;
  if (metrics) {
    if (metrics.refreshing && hasAvailableMetrics) {
      statusPill = (
        <span className="inline-flex items-center gap-1.5 rounded-full bg-amber-50 px-3 py-1 text-[11px] font-medium text-amber-800 ring-1 ring-inset ring-amber-200/80">
          <RefreshCw className="h-3 w-3 animate-spin" />
          {metrics.stale ? 'Stale · Refreshing' : 'Refreshing'}
        </span>
      );
    } else if (metrics.refreshing && !hasAvailableMetrics) {
      statusPill = (
        <span className="inline-flex items-center gap-1.5 rounded-full bg-teal-50 px-3 py-1 text-[11px] font-medium text-teal-800 ring-1 ring-inset ring-teal-200/80">
          <RefreshCw className="h-3 w-3 animate-spin" />
          Syncing TMS
        </span>
      );
    } else if (metrics.refresh_failed) {
      statusPill = (
        <span className="inline-flex items-center gap-1.5 rounded-full bg-rose-50 px-3 py-1 text-[11px] font-medium text-rose-700 ring-1 ring-inset ring-rose-200/80">
          <span className="h-1.5 w-1.5 rounded-full bg-rose-500" />
          Refresh failed{hasAvailableMetrics ? ' · showing last valid' : ''}
        </span>
      );
    } else if (metrics.stale) {
      statusPill = (
        <span className="inline-flex items-center gap-1.5 rounded-full bg-amber-50 px-3 py-1 text-[11px] font-medium text-amber-800 ring-1 ring-inset ring-amber-200/80">
          <span className="h-1.5 w-1.5 rounded-full bg-amber-500" />
          Stale cache
        </span>
      );
    } else if (hasAvailableMetrics) {
      statusPill = (
        <span className="inline-flex items-center gap-1.5 rounded-full bg-emerald-50 px-3 py-1 text-[11px] font-medium text-emerald-800 ring-1 ring-inset ring-emerald-200/80">
          <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
          {metrics.cached ? 'Live TMS · Cached' : 'Live TMS · Fresh'}
        </span>
      );
    }
  }

  const maxReasonCount =
    metrics?.by_reason?.length
      ? Math.max(1, ...metrics.by_reason.map((r) => r.total_ndrs))
      : 1;
  const maxBrandCount =
    metrics?.by_brand?.length
      ? Math.max(1, ...metrics.by_brand.map((b) => b.total_ndrs))
      : 1;

  return (
    <div className="space-y-6">
      {/* Page Header */}
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight text-slate-900">
            Operations Dashboard
          </h1>
          <p className="mt-1 text-sm text-slate-500">
            Live NDR rescue performance across shipments and AI-assisted threads.
            {hasAvailableMetrics && metrics?.last_updated_at && (
              <span className="ml-2 text-xs text-slate-400">
                Updated {formatUpdatedAt(metrics.last_updated_at)}
              </span>
            )}
          </p>
        </div>

        <div className="flex items-center gap-2.5">
          {statusPill}
          <button
            type="button"
            onClick={() => void loadMetrics({ forceRefresh: true })}
            disabled={loading || (Boolean(metrics?.refreshing) && !pollExhausted)}
            className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 bg-white px-3.5 py-2 text-xs font-semibold text-slate-700 shadow-sm transition hover:bg-slate-50 disabled:opacity-50"
          >
            <RefreshCw
              className={`h-3.5 w-3.5 ${loading || metrics?.refreshing ? 'animate-spin' : ''}`}
            />
            Refresh
          </button>
        </div>
      </div>

      {loading && !metrics && <DashboardSkeleton />}

      {error !== null && !hasAvailableMetrics && (
        <ErrorState error={error} onRetry={() => void loadMetrics({ forceRefresh: true })} />
      )}

      {isInitialColdRefresh && (
        <LoadingState
          label={
            pollExhausted
              ? 'Initial TMS sync is taking longer than expected. Click Refresh to check again.'
              : 'Syncing live operational metrics from TMS in the background...'
          }
        />
      )}

      {isColdRefreshFailed && (
        <ErrorState
          error={
            new Error(
              `Initial TMS metrics sync failed (${metrics?.refresh_error_category || 'REFRESH_FAILED'}). No incomplete or zero metrics are displayed.`,
            )
          }
          onRetry={() => void loadMetrics({ forceRefresh: true })}
        />
      )}

      {hasAvailableMetrics && (metrics?.refresh_failed || error !== null) && (
        <div
          role="alert"
          className="flex items-start gap-2.5 rounded-2xl border border-amber-200/80 bg-amber-50 px-4 py-3 text-xs text-amber-900"
        >
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
          <span>
            Background refresh failed
            {metrics?.refresh_error_category ? ` (${metrics.refresh_error_category})` : ''}
            {error instanceof Error ? `: ${error.message}` : ''}. Displaying last valid
            metrics from {formatUpdatedAt(metrics?.last_updated_at)}.
          </span>
        </div>
      )}

      {hasAvailableMetrics && metrics.total_ndrs === 0 && (
        <EmptyState
          title="No NDR shipments returned"
          description="The live TMS NDR feed returned zero shipments. Check back after new delivery exceptions arrive."
        />
      )}

      {hasAvailableMetrics && (
        <>
          {/* KPI Row */}
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-5">
            <KpiCard
              label="Total NDRs"
              value={metrics.total_ndrs}
              subtitle="Distinct AWBs from live TMS"
              icon={<PackageX className="h-4 w-4" />}
              accent="teal"
            />
            <KpiCard
              label="Rescued Shipments"
              value={metrics.rescued_shipments}
              subtitle={`Excludes ${metrics.prepaid_pending_shipments} prepaid pending`}
              icon={<CheckCircle2 className="h-4 w-4" />}
              accent="emerald"
            />
            <KpiCard
              label="Confirmed RTOs"
              value={metrics.rto_confirmations}
              subtitle="Confirmed succeeded RTO writes"
              icon={<Undo2 className="h-4 w-4" />}
              accent="red"
            />
            <KpiCard
              label="Pending Chats"
              value={metrics.pending_conversations}
              subtitle={`${metrics.uncertain_operations} uncertain write(s)`}
              icon={<Clock3 className="h-4 w-4" />}
              accent="amber"
            />
            <KpiCard
              label="Rescue Rate"
              value={`${(metrics.rescue_rate * 100).toFixed(1)}%`}
              subtitle={`Denominator: ${metrics.rescue_rate_denominator}`}
              icon={<Activity className="h-4 w-4" />}
              accent="slate"
            />
          </div>

          {/* Analytics Row: Rescue Gauge + Vertical Capsule Bar Chart */}
          <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
            {/* Rescue Performance Card */}
            <section className="surface-card flex flex-col justify-between p-6 lg:col-span-4">
              <div>
                <div className="flex items-center justify-between">
                  <h2 className="text-sm font-semibold text-slate-900">
                    Rescue Performance
                  </h2>
                  <Link
                    to="/conversations"
                    className="inline-flex items-center gap-0.5 text-xs font-medium text-teal-700 hover:underline"
                  >
                    Chats
                    <ArrowUpRight className="h-3 w-3" />
                  </Link>
                </div>
                <p className="mt-1 text-xs text-slate-400">
                  Live resolution summary (no pending writes counted)
                </p>
              </div>

              <div className="my-4">
                <RescueGauge
                  rate={metrics.rescue_rate}
                  rescued={metrics.rescued_shipments}
                  total={metrics.total_ndrs}
                />
              </div>

              <div className="grid grid-cols-2 gap-2.5 border-t border-slate-100 pt-4 text-xs">
                {[
                  { label: 'Prepaid Pending', val: metrics.prepaid_pending_shipments, dot: 'bg-amber-500' },
                  { label: 'RTO Confirmed', val: metrics.rto_confirmations, dot: 'bg-rose-500' },
                  { label: 'Opted Out', val: metrics.opted_out_shipments, dot: 'bg-slate-400' },
                  { label: 'Uncertain Writes', val: metrics.uncertain_operations, dot: 'bg-orange-500' },
                ].map((item) => (
                  <div
                    key={item.label}
                    className="flex items-center justify-between rounded-xl bg-slate-50 px-3 py-2"
                  >
                    <span className="flex items-center gap-1.5 text-[11px] text-slate-500">
                      <span className={`h-1.5 w-1.5 rounded-full ${item.dot}`} />
                      {item.label}
                    </span>
                    <strong className="tabular-nums font-semibold text-slate-900">
                      {item.val}
                    </strong>
                  </div>
                ))}
              </div>
            </section>

            {/* Vertical Capsule Bar Chart: NDR Reason Distribution */}
            <section className="surface-card flex flex-col p-6 lg:col-span-8">
              <div className="mb-5 flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h2 className="text-sm font-semibold text-slate-900">
                    NDR Reason Distribution
                  </h2>
                  <p className="mt-0.5 text-xs text-slate-400">
                    Live shipment count by failure reason code
                  </p>
                </div>
                <Link
                  to="/ndrs"
                  className="inline-flex items-center gap-1 rounded-xl border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-50"
                >
                  Open NDR Table
                  <ArrowUpRight className="h-3.5 w-3.5" />
                </Link>
              </div>

              {metrics.by_reason.length === 0 ? (
                <div className="flex flex-1 items-center justify-center py-10 text-xs text-slate-500">
                  No reason data available.
                </div>
              ) : (
                <div className="grid flex-1 grid-cols-5 items-end gap-3 pt-2 sm:gap-6">
                  {metrics.by_reason.map((row) => {
                    const heightPct = Math.max(
                      row.total_ndrs > 0 ? 8 : 0,
                      Math.round((row.total_ndrs / maxReasonCount) * 100),
                    );
                    const sharePct =
                      metrics.total_ndrs > 0
                        ? Math.round((row.total_ndrs / metrics.total_ndrs) * 100)
                        : 0;
                    return (
                      <div key={row.key} className="flex flex-col items-center gap-2">
                        <span className="tabular-nums text-xs font-semibold text-slate-800">
                          {row.total_ndrs}
                        </span>
                        <div className="relative flex h-44 w-full max-w-[56px] items-end overflow-hidden rounded-full bg-slate-100 p-1">
                          <div
                            className="w-full rounded-full bg-emerald-400/80 transition-all duration-300"
                            style={{ height: `${heightPct}%` }}
                            title={`${formatReasonLabel(row.key)}: ${row.total_ndrs} (${sharePct}%)`}
                          />
                        </div>
                        <div className="text-center">
                          <p className="text-[11px] font-medium leading-tight text-slate-700">
                            {formatReasonLabel(row.key)}
                          </p>
                          <p className="tabular-nums text-[10px] text-slate-400">
                            {sharePct}% share
                          </p>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </section>
          </div>

          {/* Bottom Row: Brand-wise Breakdown + Metric Definitions */}
          <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
            <section className="surface-card overflow-hidden lg:col-span-7">
              <div className="flex items-center justify-between border-b border-slate-100 px-6 py-4">
                <div>
                  <h2 className="text-sm font-semibold text-slate-900">
                    Brand-wise NDR Breakdown
                  </h2>
                  <p className="mt-0.5 text-xs text-slate-400">
                    Shipment volume, rescues, RTOs, and opt-outs per brand
                  </p>
                </div>
              </div>
              {metrics.by_brand.length === 0 ? (
                <div className="p-8 text-center text-xs text-slate-500">
                  No brand data available.
                </div>
              ) : (
                <div className="overflow-x-auto">
                  <table className="min-w-full divide-y divide-slate-100 text-left text-xs">
                    <thead className="bg-slate-50/70 text-[11px] font-semibold uppercase tracking-wide text-slate-400">
                      <tr>
                        <th className="px-6 py-3">Brand</th>
                        <th className="px-3 py-3">Volume</th>
                        <th className="px-3 py-3 text-right">NDRs</th>
                        <th className="px-3 py-3 text-right">Rescued</th>
                        <th className="px-3 py-3 text-right">RTO</th>
                        <th className="px-6 py-3 text-right">Rate</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100">
                      {metrics.by_brand.map((row) => {
                        const widthPct = Math.round((row.total_ndrs / maxBrandCount) * 100);
                        return (
                          <tr key={row.key} className="transition hover:bg-slate-50/80">
                            <td className="px-6 py-3 font-medium text-slate-800">
                              {row.key}
                            </td>
                            <td className="px-3 py-3 w-36">
                              <div className="h-1.5 w-full overflow-hidden rounded-full bg-slate-100">
                                <div
                                  className="h-full rounded-full bg-teal-600/80"
                                  style={{ width: `${Math.max(widthPct, row.total_ndrs > 0 ? 4 : 0)}%` }}
                                />
                              </div>
                            </td>
                            <td className="tabular-nums px-3 py-3 text-right font-semibold text-slate-900">
                              {row.total_ndrs}
                            </td>
                            <td className="tabular-nums px-3 py-3 text-right text-emerald-700">
                              {row.rescued_shipments}
                            </td>
                            <td className="tabular-nums px-3 py-3 text-right text-rose-600">
                              {row.rto_confirmations}
                            </td>
                            <td className="tabular-nums px-6 py-3 text-right font-medium text-slate-600">
                              {(row.rescue_rate * 100).toFixed(1)}%
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            <section className="surface-card p-6 lg:col-span-5">
              <h2 className="text-sm font-semibold text-slate-900">
                Metric Definitions
              </h2>
              <p className="mt-0.5 text-xs text-slate-400">
                Auditable definitions returned directly by the backend
              </p>
              <dl className="mt-4 divide-y divide-slate-100 text-xs">
                {Object.entries(metrics.metric_definitions).map(([k, v]) => (
                  <div key={k} className="py-2.5 first:pt-0 last:pb-0">
                    <dt className="font-mono text-[11px] font-semibold text-teal-800">
                      {k}
                    </dt>
                    <dd className="mt-0.5 leading-relaxed text-slate-500">{v}</dd>
                  </div>
                ))}
              </dl>
            </section>
          </div>
        </>
      )}
    </div>
  );
}
