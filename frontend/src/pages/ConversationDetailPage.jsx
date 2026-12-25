import { useCallback, useEffect, useRef, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { ArrowLeft, Package, RefreshCw } from 'lucide-react';
import { opsApi } from '../api/opsClient.js';
import { DetailSkeleton, ErrorState } from '../components/StateViews.jsx';
import { StatusBadge, formatReasonLabel } from '../components/StatusBadge.jsx';
import { TakeoverPanel } from '../components/TakeoverPanel.jsx';
import { TimelineView } from '../components/TimelineView.jsx';

const MAX_SUMMARY_PAGES = 20;

export function ConversationDetailPage() {
  const { conversationId = '' } = useParams();
  const [timeline, setTimeline] = useState(null);
  const [summary, setSummary] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  const mountedRef = useRef(true);
  const requestSeqRef = useRef(0);

  const loadData = useCallback(async () => {
    const cleanId = conversationId.trim();
    if (!cleanId) {
      setError(new Error('Missing conversation ID.'));
      setLoading(false);
      return;
    }

    const seq = requestSeqRef.current + 1;
    requestSeqRef.current = seq;
    setLoading(true);
    setError(null);

    try {
      const tl = await opsApi.getConversationTimeline(cleanId);
      if (!mountedRef.current || seq !== requestSeqRef.current) return;
      setTimeline(tl);

      let match = null;
      let offset = 0;
      const limit = 200;
      for (let page = 0; page < MAX_SUMMARY_PAGES && match === null; page += 1) {
        const convList = await opsApi.listConversations({ awb: tl.awb, offset, limit });
        if (!mountedRef.current || seq !== requestSeqRef.current) return;
        const items = Array.isArray(convList?.items) ? convList.items : [];
        match = items.find((c) => c.conversation_id === cleanId) ?? null;
        const total = Number(convList?.total_matching ?? 0);
        if (match !== null || offset + items.length >= total || items.length === 0) {
          break;
        }
        offset += items.length;
      }
      if (!mountedRef.current || seq !== requestSeqRef.current) return;
      setSummary(match);
    } catch (err) {
      if (!mountedRef.current || seq !== requestSeqRef.current) return;
      setError(err);
    } finally {
      if (mountedRef.current && seq === requestSeqRef.current) {
        setLoading(false);
      }
    }
  }, [conversationId]);

  useEffect(() => {
    mountedRef.current = true;
    void loadData();
    return () => {
      mountedRef.current = false;
    };
  }, [loadData]);

  return (
    <div className="space-y-5">
      {/* Header Bar */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <Link
            to="/conversations"
            className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-600 shadow-sm transition hover:bg-slate-50 hover:text-slate-900"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            Conversations
          </Link>
          <div>
            <h1 className="font-mono text-lg font-semibold tracking-tight text-slate-900">
              {conversationId}
            </h1>
            {timeline && (
              <p className="text-xs text-slate-500">
                Shipment{' '}
                <Link
                  to={`/shipments/${encodeURIComponent(timeline.awb)}`}
                  className="inline-flex items-center gap-1 font-mono font-semibold text-teal-700 hover:underline"
                >
                  <Package className="h-3 w-3" />
                  {timeline.awb}
                </Link>{' '}
                ·{' '}
                {timeline.tms_timeline_available
                  ? 'Merged with live TMS timeline'
                  : 'Persisted conversation records only'}
              </p>
            )}
          </div>
        </div>

        <div className="flex items-center gap-2.5">
          {loading && timeline && (
            <span className="inline-flex items-center gap-1.5 rounded-full bg-teal-50 px-3 py-1 text-[11px] font-medium text-teal-800 ring-1 ring-inset ring-teal-200/80">
              <RefreshCw className="h-3 w-3 animate-spin" />
              Refreshing
            </span>
          )}
          <button
            type="button"
            onClick={() => void loadData()}
            disabled={loading}
            className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 bg-white px-3.5 py-2 text-xs font-semibold text-slate-700 shadow-sm transition hover:bg-slate-50 disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            Refresh
          </button>
        </div>
      </div>

      {loading && !timeline && <DetailSkeleton />}
      {error !== null && (
        <ErrorState error={error} onRetry={() => void loadData()} />
      )}

      {/* Support Workspace Split View */}
      {timeline && (
        <div className="grid grid-cols-1 gap-6 xl:grid-cols-12">
          {/* Left: Clean Message & Event Canvas */}
          <section className="surface-card flex flex-col overflow-hidden xl:col-span-7">
            <div className="flex items-center justify-between border-b border-slate-100 px-5 py-3.5">
              <h2 className="text-sm font-semibold text-slate-900">
                Conversation Timeline
              </h2>
              <span className="rounded-full bg-slate-100 px-2.5 py-0.5 text-[11px] font-medium text-slate-600">
                {timeline.total_entries} event(s)
              </span>
            </div>
            <div className="flex-1 bg-[#f8faf9] p-5">
              <TimelineView entries={timeline.entries} />
            </div>
          </section>

          {/* Right: Details Inspector + Human Intervention */}
          <aside className="space-y-5 xl:col-span-5">
            {summary && (
              <div className="surface-card p-5">
                <div className="mb-3.5 flex items-center justify-between border-b border-slate-100 pb-3">
                  <h3 className="text-sm font-semibold text-slate-900">
                    Workflow Details
                  </h3>
                  <StatusBadge value={summary.conversation_status} />
                </div>

                {(summary.human_takeover || summary.has_uncertain_operation || summary.payment_mode) && (
                  <div className="mb-4 flex flex-wrap gap-1.5">
                    {summary.human_takeover && <StatusBadge value="HUMAN_TAKEOVER" />}
                    {summary.has_uncertain_operation && (
                      <StatusBadge value="UNCERTAIN_OPERATION" />
                    )}
                    {summary.payment_mode && <StatusBadge value={summary.payment_mode} />}
                  </div>
                )}

                <dl className="divide-y divide-slate-100 text-xs">
                  <div className="flex items-center justify-between py-2.5 first:pt-0">
                    <dt className="text-slate-500">NDR Reason</dt>
                    <dd className="font-semibold text-slate-800">
                      {formatReasonLabel(summary.ndr_reason)}
                    </dd>
                  </div>
                  <div className="flex items-center justify-between py-2.5">
                    <dt className="text-slate-500">Language</dt>
                    <dd className="font-semibold uppercase text-slate-800">
                      {summary.customer_language || '—'}
                    </dd>
                  </div>
                  <div className="flex items-center justify-between py-2.5">
                    <dt className="text-slate-500">Workflow Stage</dt>
                    <dd className="font-mono font-medium text-teal-800">
                      {summary.workflow_stage}
                    </dd>
                  </div>
                  <div className="flex items-center justify-between py-2.5 last:pb-0">
                    <dt className="text-slate-500">Last TMS Status</dt>
                    <dd className="font-mono font-medium text-slate-800">
                      {summary.last_tms_status || '—'}
                    </dd>
                  </div>
                </dl>

                {summary.escalation_reason && (
                  <div className="mt-3 rounded-xl border border-rose-200/80 bg-rose-50/70 px-3.5 py-2.5 text-xs text-rose-800">
                    <span className="font-semibold">Escalation note:</span>{' '}
                    {summary.escalation_reason}
                  </div>
                )}
              </div>
            )}

            {summary && (
              <TakeoverPanel conversation={summary} onUpdated={loadData} />
            )}
          </aside>
        </div>
      )}
    </div>
  );
}
