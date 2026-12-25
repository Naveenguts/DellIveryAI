import { useCallback, useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  AlertTriangle,
  ChevronLeft,
  ChevronRight,
  Package,
  RefreshCw,
  Search,
  X,
} from 'lucide-react';
import { opsApi } from '../api/opsClient.js';
import {
  EmptyState,
  ErrorState,
  LoadingState,
  TableSkeleton,
} from '../components/StateViews.jsx';
import { StatusBadge, formatReasonLabel } from '../components/StatusBadge.jsx';

const PAGE_SIZE = 20;
const POLL_INTERVAL_MS = 4000;
const MAX_POLL_ATTEMPTS = 45;

const REASON_TABS = [
  { key: '', label: 'All NDRs' },
  { key: 'CUSTOMER_NOT_REACHABLE', label: 'Not Reachable' },
  { key: 'ADDRESS_ISSUE', label: 'Address Issue' },
  { key: 'COD_NOT_READY', label: 'COD Not Ready' },
  { key: 'CUSTOMER_REFUSED', label: 'Refused' },
  { key: 'FUTURE_DELIVERY_REQUESTED', label: 'Future Delivery' },
];

const SHIPMENT_STATUSES = ['NDR', 'RESCHEDULED', 'PREPAID_PENDING', 'RTO', 'OPTED_OUT'];
const CHAT_STATUSES = ['active', 'escalated', 'resolved', 'closed'];

function formatUpdatedAt(iso) {
  if (!iso) return 'Not yet synced';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}

export function NdrManagementPage() {
  const navigate = useNavigate();
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [pollExhausted, setPollExhausted] = useState(false);

  const [searchInput, setSearchInput] = useState('');
  const [query, setQuery] = useState('');
  const [reasonCode, setReasonCode] = useState('');
  const [statusFilter, setStatusFilter] = useState('');
  const [chatStatus, setChatStatus] = useState('');
  const [offset, setOffset] = useState(0);

  const pollTimerRef = useRef(null);
  const pollCountRef = useRef(0);
  const mountedRef = useRef(true);
  const requestSeqRef = useRef(0);

  const clearPollTimer = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  const loadNdrs = useCallback(
    async ({ forceRefresh = false, isPoll = false } = {}) => {
      const seq = requestSeqRef.current + 1;
      requestSeqRef.current = seq;

      if (!isPoll) {
        clearPollTimer();
        pollCountRef.current = 0;
        setPollExhausted(false);
        setLoading(true);
        setError(null);
      }

      try {
        const res = await opsApi.listNdrs(
          {
            q: query || undefined,
            reason_code: reasonCode || undefined,
            status: statusFilter || undefined,
            conversation_status: chatStatus || undefined,
            offset,
            limit: PAGE_SIZE,
          },
          forceRefresh,
        );
        if (!mountedRef.current || seq !== requestSeqRef.current) return;
        setData(res);
        setError(null);

        if (res.refreshing) {
          if (pollCountRef.current < MAX_POLL_ATTEMPTS) {
            pollCountRef.current += 1;
            pollTimerRef.current = window.setTimeout(() => {
              void loadNdrs({ forceRefresh: false, isPoll: true });
            }, POLL_INTERVAL_MS);
          } else {
            setPollExhausted(true);
          }
        } else {
          pollCountRef.current = 0;
        }
      } catch (err) {
        if (!mountedRef.current || seq !== requestSeqRef.current) return;
        clearPollTimer();
        setError(err);
      } finally {
        if (mountedRef.current && seq === requestSeqRef.current && !isPoll) {
          setLoading(false);
        }
      }
    },
    [query, reasonCode, statusFilter, chatStatus, offset, clearPollTimer],
  );

  useEffect(() => {
    mountedRef.current = true;
    void loadNdrs();
    return () => {
      mountedRef.current = false;
      clearPollTimer();
    };
  }, [loadNdrs, clearPollTimer]);

  function applySearch(e) {
    e.preventDefault();
    setOffset(0);
    setQuery(searchInput.trim());
  }

  function resetFilters() {
    setSearchInput('');
    setQuery('');
    setReasonCode('');
    setStatusFilter('');
    setChatStatus('');
    setOffset(0);
  }

  const hasAvailableData = Boolean(data && data.data_available);
  const isInitialColdRefresh = Boolean(
    data && !data.data_available && data.refreshing && error === null,
  );
  const isColdRefreshFailed = Boolean(
    data && !data.data_available && !data.refreshing && data.refresh_failed,
  );

  const total = data?.total_matching ?? 0;
  const start = total === 0 ? 0 : offset + 1;
  const end = Math.min(offset + PAGE_SIZE, total);
  const hasFilters = Boolean(query || reasonCode || statusFilter || chatStatus);

  let statusPill = null;
  if (data) {
    if (data.refreshing && hasAvailableData) {
      statusPill = (
        <span className="inline-flex items-center gap-1.5 rounded-full bg-amber-50 px-3 py-1 text-[11px] font-medium text-amber-800 ring-1 ring-inset ring-amber-200/80">
          <RefreshCw className="h-3 w-3 animate-spin" />
          {data.stale ? 'Stale · Refreshing' : 'Refreshing'}
        </span>
      );
    } else if (data.refreshing && !hasAvailableData) {
      statusPill = (
        <span className="inline-flex items-center gap-1.5 rounded-full bg-teal-50 px-3 py-1 text-[11px] font-medium text-teal-800 ring-1 ring-inset ring-teal-200/80">
          <RefreshCw className="h-3 w-3 animate-spin" />
          Syncing TMS
        </span>
      );
    } else if (data.refresh_failed) {
      statusPill = (
        <span className="inline-flex items-center gap-1.5 rounded-full bg-rose-50 px-3 py-1 text-[11px] font-medium text-rose-700 ring-1 ring-inset ring-rose-200/80">
          Refresh failed{hasAvailableData ? ' · showing last valid' : ''}
        </span>
      );
    } else if (hasAvailableData) {
      statusPill = (
        <span className="inline-flex items-center gap-1.5 rounded-full bg-emerald-50 px-3 py-1 text-[11px] font-medium text-emerald-800 ring-1 ring-inset ring-emerald-200/80">
          <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
          {data.stale ? 'Stale cache' : data.cached ? 'Live TMS · Cached' : 'Live TMS · Fresh'}
        </span>
      );
    }
  }

  return (
    <div className="space-y-5">
      {/* Header */}
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight text-slate-900">
            NDR Management
          </h1>
          <p className="mt-1 text-sm text-slate-500">
            Search, filter, and inspect live non-delivery exceptions from TMS.
            {hasAvailableData && data?.last_updated_at && (
              <span className="ml-2 text-xs text-slate-400">
                Updated {formatUpdatedAt(data.last_updated_at)}
              </span>
            )}
          </p>
        </div>

        <div className="flex items-center gap-2.5">
          {statusPill}
          <button
            type="button"
            onClick={() => void loadNdrs({ forceRefresh: true })}
            disabled={loading || (Boolean(data?.refreshing) && !pollExhausted)}
            className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 bg-white px-3.5 py-2 text-xs font-semibold text-slate-700 shadow-sm transition hover:bg-slate-50 disabled:opacity-50"
          >
            <RefreshCw
              className={`h-3.5 w-3.5 ${loading || data?.refreshing ? 'animate-spin' : ''}`}
            />
            Refresh
          </button>
        </div>
      </div>

      {/* Unified Surface Container: Pill Tabs + Filter Toolbar + Table */}
      <div className="surface-card overflow-hidden">
        {/* Pill Filter Tabs */}
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-100 px-5 py-3.5">
          <div className="flex flex-wrap items-center gap-1.5">
            {REASON_TABS.map((tab) => {
              const active = reasonCode === tab.key;
              return (
                <button
                  key={tab.key || 'all'}
                  type="button"
                  onClick={() => {
                    setOffset(0);
                    setReasonCode(tab.key);
                  }}
                  className={`rounded-lg px-3 py-1.5 text-xs font-medium transition ${
                    active
                      ? 'bg-teal-700 text-white shadow-sm'
                      : 'border border-slate-200 bg-white text-slate-600 hover:bg-slate-50 hover:text-slate-900'
                  }`}
                >
                  {tab.label}
                </button>
              );
            })}
          </div>

          {hasFilters && (
            <button
              type="button"
              onClick={resetFilters}
              className="inline-flex items-center gap-1 text-xs font-medium text-teal-700 hover:underline"
            >
              <X className="h-3.5 w-3.5" />
              Clear all
            </button>
          )}
        </div>

        {/* Search & Secondary Filters */}
        <div className="flex flex-wrap items-center gap-3 border-b border-slate-100 bg-slate-50/50 px-5 py-3">
          <form onSubmit={applySearch} className="flex min-w-[240px] flex-1 gap-2">
            <div className="relative flex-1">
              <Search className="absolute left-3 top-2.5 h-3.5 w-3.5 text-slate-400" />
              <input
                type="text"
                value={searchInput}
                onChange={(e) => setSearchInput(e.target.value)}
                placeholder="Search AWB, brand, reason, or city..."
                className="w-full rounded-xl border border-slate-200 bg-white py-2 pl-9 pr-3 text-xs text-slate-800 placeholder-slate-400 transition focus:border-teal-600 focus:outline-none focus:ring-2 focus:ring-teal-600/15"
              />
            </div>
            <button
              type="submit"
              className="rounded-xl bg-slate-900 px-3.5 py-2 text-xs font-semibold text-white transition hover:bg-slate-800"
            >
              Search
            </button>
          </form>

          <select
            value={statusFilter}
            onChange={(e) => {
              setOffset(0);
              setStatusFilter(e.target.value);
            }}
            className="rounded-xl border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-700 focus:border-teal-600 focus:outline-none focus:ring-2 focus:ring-teal-600/15"
          >
            <option value="">All Ship. Status</option>
            {SHIPMENT_STATUSES.map((s) => (
              <option key={s} value={s}>
                {s.replace(/_/g, ' ')}
              </option>
            ))}
          </select>

          <select
            value={chatStatus}
            onChange={(e) => {
              setOffset(0);
              setChatStatus(e.target.value);
            }}
            className="rounded-xl border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-700 focus:border-teal-600 focus:outline-none focus:ring-2 focus:ring-teal-600/15"
          >
            <option value="">All Chat Status</option>
            {CHAT_STATUSES.map((s) => (
              <option key={s} value={s}>
                {s.charAt(0).toUpperCase() + s.slice(1)}
              </option>
            ))}
          </select>
        </div>

        {/* Alerts & States */}
        {loading && !data && (
          <div className="p-4">
            <TableSkeleton rows={8} />
          </div>
        )}

        {error !== null && !hasAvailableData && (
          <div className="p-5">
            <ErrorState error={error} onRetry={() => void loadNdrs({ forceRefresh: true })} />
          </div>
        )}

        {isInitialColdRefresh && (
          <div className="p-5">
            <LoadingState
              label={
                pollExhausted
                  ? 'Initial TMS sync is taking longer than expected. Click Refresh to check again.'
                  : 'Syncing live NDR shipments from TMS in the background...'
              }
            />
          </div>
        )}

        {isColdRefreshFailed && (
          <div className="p-5">
            <ErrorState
              error={
                new Error(
                  `Initial TMS NDR sync failed (${data?.refresh_error_category || 'REFRESH_FAILED'}). No incomplete records are displayed.`,
                )
              }
              onRetry={() => void loadNdrs({ forceRefresh: true })}
            />
          </div>
        )}

        {hasAvailableData && (data?.refresh_failed || error !== null) && (
          <div
            role="alert"
            className="m-4 flex items-start gap-2.5 rounded-xl border border-amber-200/80 bg-amber-50 px-4 py-3 text-xs text-amber-900"
          >
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
            <span>
              Background refresh failed
              {data?.refresh_error_category ? ` (${data.refresh_error_category})` : ''}
              {error instanceof Error ? `: ${error.message}` : ''}. Displaying last valid
              records from {formatUpdatedAt(data?.last_updated_at)}.
            </span>
          </div>
        )}

        {hasAvailableData && data.items.length === 0 && (
          <div className="p-6">
            <EmptyState
              title="No matching NDR records"
              description="Try clearing your search query or adjusting the selected filters."
              action={
                hasFilters ? (
                  <button
                    type="button"
                    onClick={resetFilters}
                    className="rounded-xl bg-teal-700 px-3.5 py-2 text-xs font-semibold text-white hover:bg-teal-800"
                  >
                    Clear filters
                  </button>
                ) : null
              }
            />
          </div>
        )}

        {hasAvailableData && data.items.length > 0 && (
          <>
            <div className="overflow-x-auto">
              <table className="min-w-full divide-y divide-slate-100 text-left text-xs">
                <thead className="bg-slate-50/70 text-[11px] font-semibold uppercase tracking-wide text-slate-400">
                  <tr>
                    <th className="px-5 py-3.5">Shipment / AWB</th>
                    <th className="px-4 py-3.5">Brand</th>
                    <th className="px-4 py-3.5">NDR Reason</th>
                    <th className="px-4 py-3.5">City</th>
                    <th className="px-4 py-3.5">Shipment Status</th>
                    <th className="px-4 py-3.5">Conversation</th>
                    <th className="px-5 py-3.5 text-right">Attempt</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {data.items.map((item) => (
                    <tr
                      key={item.awb}
                      onClick={() => navigate(`/shipments/${encodeURIComponent(item.awb)}`)}
                      className="cursor-pointer transition hover:bg-teal-50/35"
                    >
                      <td className="px-5 py-3.5">
                        <div className="flex items-center gap-3">
                          <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-slate-100 text-slate-500">
                            <Package className="h-4 w-4" />
                          </div>
                          <div>
                            <p className="font-mono text-[12.5px] font-semibold text-teal-800">
                              {item.awb}
                            </p>
                            {item.ndr_id && (
                              <p className="text-[10.5px] text-slate-400">
                                {item.ndr_id}
                              </p>
                            )}
                          </div>
                        </div>
                      </td>
                      <td className="px-4 py-3.5 font-medium text-slate-800">
                        {item.brand || '—'}
                      </td>
                      <td className="px-4 py-3.5 text-slate-600">
                        {formatReasonLabel(item.reason_code)}
                      </td>
                      <td className="px-4 py-3.5 text-slate-600">{item.city || '—'}</td>
                      <td className="px-4 py-3.5">
                        <StatusBadge value={item.shipment_status} />
                      </td>
                      <td className="px-4 py-3.5">
                        {item.conversation ? (
                          <div className="flex flex-wrap items-center gap-1">
                            <StatusBadge
                              value={`CHAT_${item.conversation.conversation_status.toUpperCase()}`}
                            />
                            {item.conversation.human_takeover && (
                              <StatusBadge value="HUMAN_TAKEOVER" />
                            )}
                          </div>
                        ) : (
                          <span className="text-[11px] text-slate-400">Not started</span>
                        )}
                      </td>
                      <td className="tabular-nums px-5 py-3.5 text-right font-medium text-slate-600">
                        {item.attempt_no ?? '—'}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-3 border-t border-slate-100 bg-slate-50/40 px-5 py-3 text-xs text-slate-500">
              <span>
                Showing <strong className="text-slate-800">{start}–{end}</strong> of{' '}
                <strong className="text-slate-800">{total}</strong>
                {data.stale ? ' · stale cache' : data.cached ? ' · cached' : ''}
              </span>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  disabled={offset === 0}
                  onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
                  className="inline-flex items-center gap-1 rounded-xl border border-slate-200 bg-white px-3 py-1.5 font-medium text-slate-700 transition hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  <ChevronLeft className="h-3.5 w-3.5" />
                  Previous
                </button>
                <button
                  type="button"
                  disabled={offset + PAGE_SIZE >= total}
                  onClick={() => setOffset(offset + PAGE_SIZE)}
                  className="inline-flex items-center gap-1 rounded-xl border border-slate-200 bg-white px-3 py-1.5 font-medium text-slate-700 transition hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  Next
                  <ChevronRight className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
