import { useCallback, useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { MessageSquareText, RefreshCw } from 'lucide-react';
import { opsApi } from '../api/opsClient.js';
import { EmptyState, ErrorState, TableSkeleton } from '../components/StateViews.jsx';
import { StatusBadge, formatReasonLabel } from '../components/StatusBadge.jsx';

export function ConversationsPage() {
  const navigate = useNavigate();
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  const [statusFilter, setStatusFilter] = useState('');
  const [languageFilter, setLanguageFilter] = useState('');

  const loadConversations = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await opsApi.listConversations({
        status: statusFilter || undefined,
        language: languageFilter || undefined,
        limit: 50,
      });
      setData(res);
    } catch (err) {
      setError(err);
    } finally {
      setLoading(false);
    }
  }, [statusFilter, languageFilter]);

  useEffect(() => {
    void loadConversations();
  }, [loadConversations]);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight text-slate-900">
            Conversations
          </h1>
          <p className="mt-1 text-sm text-slate-500">
            Persisted customer rescue threads with workflow state and takeover indicators.
          </p>
        </div>
        <div className="flex items-center gap-2.5">
          {loading && data && (
            <span className="inline-flex items-center gap-1.5 rounded-full bg-teal-50 px-3 py-1 text-[11px] font-medium text-teal-800 ring-1 ring-inset ring-teal-200/80">
              <RefreshCw className="h-3 w-3 animate-spin" />
              Refreshing
            </span>
          )}
          <button
            type="button"
            onClick={() => void loadConversations()}
            disabled={loading}
            className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 bg-white px-3.5 py-2 text-xs font-semibold text-slate-700 shadow-sm transition hover:bg-slate-50 disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            Refresh
          </button>
        </div>
      </div>

      <div className="surface-card overflow-hidden">
        <div className="flex flex-wrap items-center gap-3 border-b border-slate-100 bg-slate-50/50 px-5 py-3.5">
          <select
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            className="rounded-xl border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-700 focus:border-teal-600 focus:outline-none focus:ring-2 focus:ring-teal-600/15"
          >
            <option value="">All Statuses</option>
            <option value="active">Active</option>
            <option value="escalated">Escalated</option>
            <option value="resolved">Resolved</option>
            <option value="closed">Closed</option>
          </select>

          <select
            value={languageFilter}
            onChange={(e) => setLanguageFilter(e.target.value)}
            className="rounded-xl border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-700 focus:border-teal-600 focus:outline-none focus:ring-2 focus:ring-teal-600/15"
          >
            <option value="">All Languages</option>
            <option value="en">English</option>
            <option value="hi">Hindi</option>
            <option value="hinglish">Hinglish</option>
            <option value="ta">Tamil</option>
          </select>

          {data && (
            <span className="ml-auto text-xs text-slate-400">
              <strong className="text-slate-700">{data.total_matching}</strong> thread(s)
            </span>
          )}
        </div>

        {loading && !data && (
          <div className="p-4">
            <TableSkeleton rows={6} />
          </div>
        )}
        {error !== null && (
          <div className="p-5">
            <ErrorState error={error} onRetry={() => void loadConversations()} />
          </div>
        )}
        {!loading && error === null && data && data.items.length === 0 && (
          <div className="p-6">
            <EmptyState
              title="No conversations found"
              description="No persisted conversations match the selected filters."
            />
          </div>
        )}

        {data && data.items.length > 0 && (
          <div className="overflow-x-auto">
            <table className="min-w-full divide-y divide-slate-100 text-left text-xs">
              <thead className="bg-slate-50/70 text-[11px] font-semibold uppercase tracking-wide text-slate-400">
                <tr>
                  <th className="px-5 py-3.5">Conversation</th>
                  <th className="px-4 py-3.5">AWB</th>
                  <th className="px-4 py-3.5">NDR Reason</th>
                  <th className="px-4 py-3.5">Language</th>
                  <th className="px-4 py-3.5">Status</th>
                  <th className="px-4 py-3.5">Workflow Stage</th>
                  <th className="px-5 py-3.5">Flags</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {data.items.map((conv) => (
                  <tr
                    key={conv.conversation_id}
                    onClick={() =>
                      navigate(`/conversations/${encodeURIComponent(conv.conversation_id)}`)
                    }
                    className="cursor-pointer transition hover:bg-teal-50/35"
                  >
                    <td className="px-5 py-3.5">
                      <div className="flex items-center gap-2.5">
                        <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-teal-50 text-teal-700">
                          <MessageSquareText className="h-4 w-4" />
                        </div>
                        <span className="font-mono text-[12.5px] font-semibold text-teal-800">
                          {conv.conversation_id}
                        </span>
                      </div>
                    </td>
                    <td className="px-4 py-3.5 font-mono text-slate-700">{conv.awb}</td>
                    <td className="px-4 py-3.5 text-slate-600">
                      {formatReasonLabel(conv.ndr_reason)}
                    </td>
                    <td className="px-4 py-3.5 uppercase text-slate-500">
                      {conv.customer_language || '—'}
                    </td>
                    <td className="px-4 py-3.5">
                      <StatusBadge value={conv.conversation_status} />
                    </td>
                    <td className="px-4 py-3.5 font-mono text-[11px] text-slate-600">
                      {conv.workflow_stage}
                    </td>
                    <td className="px-5 py-3.5">
                      <div className="flex flex-wrap gap-1">
                        {conv.human_takeover && <StatusBadge value="HUMAN_TAKEOVER" />}
                        {conv.has_uncertain_operation && (
                          <StatusBadge value="UNCERTAIN_OPERATION" />
                        )}
                        {conv.payment_mode === 'PREPAID_PENDING' && (
                          <StatusBadge value="PREPAID_PENDING" />
                        )}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}
