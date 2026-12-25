import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import {
  ArrowLeft,
  CalendarClock,
  CheckCircle2,
  MapPin,
  MessageSquareText,
  Package,
  PackageX,
  RefreshCw,
  ShieldCheck,
  Truck,
  Wrench,
} from 'lucide-react';
import { ApiError, opsApi } from '../api/opsClient.js';
import { DetailSkeleton, EmptyState, ErrorState } from '../components/StateViews.jsx';
import { StatusBadge, formatReasonLabel } from '../components/StatusBadge.jsx';
import { TakeoverPanel } from '../components/TakeoverPanel.jsx';
import { TimelineView } from '../components/TimelineView.jsx';

export function ShipmentDetailPage() {
  const { awb = '' } = useParams();
  const [detail, setDetail] = useState(null);
  const [timeline, setTimeline] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [activeTab, setActiveTab] = useState('timeline');

  const mountedRef = useRef(true);
  const requestSeqRef = useRef(0);

  const loadShipment = useCallback(async () => {
    const cleanAwb = awb.trim();
    if (!cleanAwb) {
      setError(new Error('Missing AWB parameter.'));
      setLoading(false);
      return;
    }
    const seq = requestSeqRef.current + 1;
    requestSeqRef.current = seq;
    setLoading(true);
    setError(null);
    try {
      const ship = await opsApi.getShipmentDetail(cleanAwb);
      if (!mountedRef.current || seq !== requestSeqRef.current) return;
      setDetail(ship);
      if (ship.conversation) {
        try {
          const tl = await opsApi.getConversationTimeline(ship.conversation.conversation_id);
          if (mountedRef.current && seq === requestSeqRef.current) {
            setTimeline(tl);
          }
        } catch {
          if (mountedRef.current && seq === requestSeqRef.current) {
            setTimeline(null);
          }
        }
      } else {
        setTimeline(null);
      }
    } catch (err) {
      if (!mountedRef.current || seq !== requestSeqRef.current) return;
      setError(err);
    } finally {
      if (mountedRef.current && seq === requestSeqRef.current) {
        setLoading(false);
      }
    }
  }, [awb]);

  useEffect(() => {
    mountedRef.current = true;
    void loadShipment();
    return () => {
      mountedRef.current = false;
    };
  }, [loadShipment]);

  const combinedEvents = useMemo(() => {
    if (!detail) return [];
    const items = [];
    if (Array.isArray(detail.tms_timeline)) {
      detail.tms_timeline.forEach((ev) => {
        items.push({
          kind: 'tms_event',
          timestamp: ev.timestamp || ev.at || ev.created_at || null,
          title: String(ev.event || ev.type || ev.status || 'Shipment Event').replace(/_/g, ' '),
          description: ev.note || ev.reason || ev.status || null,
          status: ev.status ? String(ev.status) : null,
        });
      });
    }
    if (Array.isArray(detail.operations)) {
      detail.operations.forEach((op) => {
        items.push({
          kind: 'operation',
          timestamp: op.updated_at || op.created_at || null,
          title: `TMS Operation: ${op.operation_type}`,
          description: op.error_category ? `Error category: ${op.error_category}` : `Status: ${op.status}`,
          status: op.status,
        });
      });
    }
    items.sort((a, b) => {
      const ta = a.timestamp ? Date.parse(a.timestamp) : 0;
      const tb = b.timestamp ? Date.parse(b.timestamp) : 0;
      return tb - ta; // Newest first
    });
    return items;
  }, [detail]);

  const isNotFound = error instanceof ApiError && error.status === 404;

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <Link
            to="/ndrs"
            className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-600 shadow-sm transition hover:bg-slate-50 hover:text-slate-900"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            Back to NDRs
          </Link>
          <div>
            <h1 className="text-xl font-semibold tracking-tight text-slate-900">
              Shipment Details
            </h1>
            <p className="inline-flex items-center gap-1 text-xs text-slate-500">
              <ShieldCheck className="h-3.5 w-3.5 text-teal-600" />
              Sanitized view — customer phone, name, street address, and API keys masked
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2.5">
          {loading && detail && (
            <span className="inline-flex items-center gap-1.5 rounded-full bg-teal-50 px-3 py-1 text-[11px] font-medium text-teal-800 ring-1 ring-inset ring-teal-200/80">
              <RefreshCw className="h-3 w-3 animate-spin" />
              Refreshing
            </span>
          )}
          <button
            type="button"
            onClick={() => void loadShipment()}
            disabled={loading}
            className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 bg-white px-3.5 py-2 text-xs font-semibold text-slate-700 shadow-sm transition hover:bg-slate-50 disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            Refresh
          </button>
        </div>
      </div>

      {loading && !detail && <DetailSkeleton />}
      {error !== null && !detail && isNotFound && (
        <div className="surface-card flex flex-col items-center justify-center px-6 py-16 text-center">
          <div className="mb-3 flex h-12 w-12 items-center justify-center rounded-2xl bg-slate-100 text-slate-400">
            <PackageX className="h-6 w-6" />
          </div>
          <h2 className="text-base font-semibold text-slate-900">Shipment not found</h2>
          <p className="mt-1 max-w-md text-xs leading-relaxed text-slate-500">
            No shipment record exists in the live TMS for AWB{' '}
            <span className="font-mono font-semibold text-slate-700">{awb}</span>.
          </p>
          <div className="mt-5 flex items-center gap-2.5">
            <Link
              to="/ndrs"
              className="rounded-xl bg-teal-700 px-4 py-2 text-xs font-semibold text-white transition hover:bg-teal-800"
            >
              Back to NDR Management
            </Link>
            <button
              type="button"
              onClick={() => void loadShipment()}
              className="rounded-xl border border-slate-200 bg-white px-4 py-2 text-xs font-semibold text-slate-700 transition hover:bg-slate-50"
            >
              Retry
            </button>
          </div>
        </div>
      )}
      {error !== null && !detail && !isNotFound && (
        <ErrorState error={error} onRetry={() => void loadShipment()} />
      )}
      {error !== null && detail && (
        <ErrorState error={error} onRetry={() => void loadShipment()} />
      )}

      {detail && (
        <div className="grid grid-cols-1 gap-6 xl:grid-cols-12">
          {/* LEFT COLUMN: Overview + Underline Tabs + Vertical Step Timeline / Operations */}
          <div className="space-y-5 xl:col-span-8">
            {/* Hero Shipment Summary Card */}
            <section className="surface-card p-6">
              <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-100 pb-4">
                <div className="flex items-center gap-3">
                  <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-teal-50 text-teal-700 ring-1 ring-inset ring-teal-200/70">
                    <Package className="h-5 w-5" />
                  </div>
                  <div>
                    <p className="font-mono text-lg font-bold tracking-tight text-slate-900">
                      {detail.awb}
                    </p>
                    <p className="text-xs text-slate-500">
                      {detail.brand || 'Unknown brand'}
                      {detail.cached ? ' · cached snapshot' : ''}
                    </p>
                  </div>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  {detail.shipment_status && <StatusBadge value={detail.shipment_status} />}
                  {detail.indicators
                    .filter((ind) => ind !== detail.shipment_status)
                    .map((ind) => (
                      <StatusBadge key={ind} value={ind} />
                    ))}
                </div>
              </div>

              <dl className="mt-5 grid grid-cols-2 gap-5 text-xs sm:grid-cols-4">
                <div>
                  <dt className="text-[11px] font-medium text-slate-400">Payment Mode</dt>
                  <dd className="mt-1 font-semibold text-slate-900">
                    {detail.payment_mode || '—'}
                  </dd>
                </div>
                <div>
                  <dt className="text-[11px] font-medium text-slate-400">COD Amount</dt>
                  <dd className="tabular-nums mt-1 font-semibold text-slate-900">
                    {detail.cod_amount !== null ? `₹${detail.cod_amount}` : '—'}
                  </dd>
                </div>
                <div>
                  <dt className="text-[11px] font-medium text-slate-400">City / Pincode</dt>
                  <dd className="mt-1 font-semibold text-slate-900">
                    {detail.city || '—'} {detail.pincode ? `(${detail.pincode})` : ''}
                  </dd>
                </div>
                <div>
                  <dt className="text-[11px] font-medium text-slate-400">NDR Reason</dt>
                  <dd className="mt-1 font-semibold text-slate-900">
                    {detail.conversation
                      ? formatReasonLabel(detail.conversation.ndr_reason)
                      : '—'}
                  </dd>
                </div>
              </dl>

              {detail.next_attempt && (
                <div className="mt-5 flex items-center gap-2.5 rounded-xl border border-emerald-200/80 bg-emerald-50/70 px-4 py-2.5 text-xs text-emerald-900">
                  <CalendarClock className="h-4 w-4 shrink-0 text-emerald-600" />
                  <span>
                    Scheduled next attempt:{' '}
                    <strong>{detail.next_attempt.date || '—'}</strong>
                    {detail.next_attempt.slot ? ` (${detail.next_attempt.slot})` : ''}
                  </span>
                </div>
              )}
            </section>

            {/* Underline Tab Bar (inspired by modern logistics profiles) */}
            <div className="flex items-center gap-6 border-b border-slate-200 px-1">
              {[
                { key: 'timeline', label: 'Shipment Progress' },
                { key: 'operations', label: `TMS Operations (${detail.operations.length})` },
                ...(detail.conversation ? [{ key: 'conversation', label: 'Conversation History' }] : []),
              ].map((tab) => {
                const active = activeTab === tab.key;
                return (
                  <button
                    key={tab.key}
                    type="button"
                    onClick={() => setActiveTab(tab.key)}
                    className={`relative pb-3 text-xs font-semibold transition ${
                      active ? 'text-teal-800' : 'text-slate-500 hover:text-slate-800'
                    }`}
                  >
                    {tab.label}
                    {active && (
                      <span className="absolute inset-x-0 bottom-0 h-0.5 rounded-full bg-teal-700" />
                    )}
                  </button>
                );
              })}
            </div>

            {/* Tab 1: Vertical Step Timeline (TMS events + persisted operations) */}
            {activeTab === 'timeline' && (
              <div>
                {combinedEvents.length === 0 ? (
                  <EmptyState
                    title="No timeline events recorded"
                    description="No TMS delivery events or write operations have been recorded for this AWB yet."
                  />
                ) : (
                  <div className="relative space-y-4 pl-2">
                    {combinedEvents.map((ev, idx) => {
                      const isLatest = idx === 0;
                      const isOp = ev.kind === 'operation';
                      return (
                        <div key={`step-${idx}`} className="relative flex gap-4">
                          {idx < combinedEvents.length - 1 && (
                            <span className="absolute left-[17px] top-10 bottom-[-16px] w-px border-l border-dashed border-slate-300" />
                          )}
                          <div
                            className={`z-10 flex h-9 w-9 shrink-0 items-center justify-center rounded-full ring-4 ring-[#f4f6f5] ${
                              isLatest
                                ? 'bg-teal-700 text-white'
                                : 'bg-white text-slate-500 border border-slate-200'
                            }`}
                          >
                            {isOp ? (
                              <Wrench className="h-4 w-4" />
                            ) : isLatest ? (
                              <Truck className="h-4 w-4" />
                            ) : (
                              <CheckCircle2 className="h-4 w-4" />
                            )}
                          </div>
                          <div
                            className={`flex-1 rounded-2xl border bg-white p-4 shadow-sm ${
                              isLatest
                                ? 'border-teal-500/70 ring-1 ring-teal-500/15'
                                : 'border-slate-200/80'
                            }`}
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <span className="text-sm font-semibold text-slate-900">
                                {ev.title}
                              </span>
                              {ev.status && <StatusBadge value={String(ev.status)} />}
                            </div>
                            {ev.timestamp && (
                              <p className="mt-1 text-[11px] text-slate-400">
                                {new Date(ev.timestamp).toLocaleString(undefined, {
                                  dateStyle: 'medium',
                                  timeStyle: 'short',
                                })}
                              </p>
                            )}
                            {ev.description && (
                              <p className="mt-2 text-xs leading-relaxed text-slate-600">
                                {String(ev.description)}
                              </p>
                            )}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            )}

            {/* Tab 2: Persisted TMS Operations */}
            {activeTab === 'operations' && (
              <section className="surface-card overflow-hidden">
                {detail.operations.length === 0 ? (
                  <div className="p-10 text-center text-xs text-slate-500">
                    No persisted TMS write operations recorded for this shipment.
                  </div>
                ) : (
                  <div className="overflow-x-auto">
                    <table className="min-w-full divide-y divide-slate-100 text-left text-xs">
                      <thead className="bg-slate-50/70 text-[11px] font-semibold uppercase tracking-wide text-slate-400">
                        <tr>
                          <th className="px-5 py-3">Operation</th>
                          <th className="px-4 py-3">Status</th>
                          <th className="px-4 py-3">Error Category</th>
                          <th className="px-5 py-3 text-right">Updated</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-100">
                        {detail.operations.map((op) => (
                          <tr key={op.operation_id} className="hover:bg-slate-50/70">
                            <td className="px-5 py-3.5 font-mono font-semibold text-slate-800">
                              <span className="inline-flex items-center gap-2">
                                <Wrench className="h-3.5 w-3.5 text-slate-400" />
                                {op.operation_type}
                              </span>
                            </td>
                            <td className="px-4 py-3.5">
                              <StatusBadge value={op.status} />
                            </td>
                            <td className="px-4 py-3.5 font-mono text-rose-600">
                              {op.error_category || '—'}
                            </td>
                            <td className="px-5 py-3.5 text-right text-slate-500">
                              {new Date(op.updated_at).toLocaleString()}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </section>
            )}

            {/* Tab 3: Conversation History (when linked) */}
            {activeTab === 'conversation' && detail.conversation && (
              <div className="space-y-3">
                <div className="flex items-center justify-between">
                  <h2 className="text-sm font-semibold text-slate-900">
                    Unified Conversation Timeline
                  </h2>
                  <Link
                    to={`/conversations/${encodeURIComponent(detail.conversation.conversation_id)}`}
                    className="inline-flex items-center gap-1 text-xs font-medium text-teal-700 hover:underline"
                  >
                    <MessageSquareText className="h-3.5 w-3.5" />
                    Open full workspace
                  </Link>
                </div>
                {timeline && <TimelineView entries={timeline.entries} />}
              </div>
            )}
          </div>

          {/* RIGHT COLUMN: Location & Privacy + Linked Conversation + Takeover */}
          <div className="space-y-5 xl:col-span-4">
            <section className="surface-card p-5">
              <h2 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                Delivery Location
              </h2>
              <div className="mt-3 flex items-start gap-3">
                <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-slate-100 text-slate-600">
                  <MapPin className="h-4 w-4" />
                </div>
                <div className="text-xs">
                  <p className="font-semibold text-slate-900">
                    {detail.city || 'City unavailable'}
                  </p>
                  <p className="mt-0.5 text-slate-500">
                    Pincode: <span className="font-mono font-medium text-slate-700">{detail.pincode || '—'}</span>
                  </p>
                  <p className="mt-2 rounded-lg bg-slate-50 px-2.5 py-1.5 text-[11px] text-slate-500 ring-1 ring-inset ring-slate-200/70">
                    Street address, recipient name, and phone number are masked in ops views.
                  </p>
                </div>
              </div>
            </section>

            {!detail.conversation ? (
              <EmptyState
                title="No linked conversation"
                description="Once an AI rescue thread starts for this AWB, status and takeover controls will appear here."
              />
            ) : (
              <>
                <section className="surface-card p-5">
                  <div className="flex items-center justify-between gap-2">
                    <h2 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                      Linked Conversation
                    </h2>
                    <StatusBadge value={detail.conversation.conversation_status} />
                  </div>
                  <p className="mt-2.5 font-mono text-xs font-semibold text-slate-900">
                    {detail.conversation.conversation_id}
                  </p>
                  <dl className="mt-3 grid grid-cols-2 gap-2.5 text-xs">
                    <div className="rounded-lg bg-slate-50 px-3 py-2">
                      <dt className="text-[10.5px] text-slate-400">Stage</dt>
                      <dd className="font-mono font-medium text-slate-800">
                        {detail.conversation.workflow_stage}
                      </dd>
                    </div>
                    <div className="rounded-lg bg-slate-50 px-3 py-2">
                      <dt className="text-[10.5px] text-slate-400">Language</dt>
                      <dd className="font-medium uppercase text-slate-800">
                        {detail.conversation.customer_language || '—'}
                      </dd>
                    </div>
                  </dl>
                  <Link
                    to={`/conversations/${encodeURIComponent(detail.conversation.conversation_id)}`}
                    className="mt-4 inline-flex w-full items-center justify-center gap-1.5 rounded-xl bg-teal-700 px-3.5 py-2 text-xs font-semibold text-white transition hover:bg-teal-800"
                  >
                    <MessageSquareText className="h-3.5 w-3.5" />
                    Open Conversation Detail
                  </Link>
                </section>

                <TakeoverPanel conversation={detail.conversation} onUpdated={loadShipment} />
              </>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
