import { Bot, ShieldAlert, Truck, User, UserCheck, Wrench } from 'lucide-react';
import { StatusBadge } from './StatusBadge.jsx';

function formatTime(ts) {
  if (!ts) return 'Timestamp unavailable';
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return ts;
  return d.toLocaleString(undefined, {
    dateStyle: 'medium',
    timeStyle: 'short',
  });
}

export function TimelineView({ entries }) {
  if (entries.length === 0) {
    return (
      <div className="rounded-2xl border border-dashed border-slate-300 bg-white px-6 py-12 text-center text-sm text-slate-500">
        No timeline events recorded yet.
      </div>
    );
  }

  return (
    <div className="relative space-y-4">
      {entries.map((entry, idx) => {
        const ts = formatTime(entry.timestamp);

        if (entry.source === 'message') {
          const isCustomer = entry.actor === 'customer';
          const isOperator = entry.actor === 'operator';
          const intent =
            typeof entry.metadata?.detected_intent === 'string'
              ? entry.metadata.detected_intent
              : null;

          const containerAlign = isCustomer ? 'items-start' : 'items-end';
          const bubbleStyle = isCustomer
            ? 'bg-white border border-slate-200/90 text-slate-800 rounded-tl-sm'
            : isOperator
              ? 'bg-slate-900 text-white rounded-tr-sm'
              : 'bg-teal-700 text-white rounded-tr-sm';
          const metaColor = isCustomer ? 'text-slate-400' : 'text-teal-100/90';
          const label = isCustomer
            ? 'Customer'
            : isOperator
              ? 'Human Operator'
              : 'AI Agent';
          const Icon = isCustomer ? User : isOperator ? UserCheck : Bot;

          return (
            <div key={`${entry.source}-${idx}`} className={`flex flex-col ${containerAlign}`}>
              <div className={`max-w-[88%] rounded-2xl px-4 py-3 shadow-sm sm:max-w-[82%] ${bubbleStyle}`}>
                <div className={`mb-1.5 flex flex-wrap items-center gap-2 text-[11px] font-medium ${metaColor}`}>
                  <Icon className="h-3.5 w-3.5" />
                  <span className={isCustomer ? 'font-semibold text-slate-700' : 'font-semibold text-white'}>
                    {label}
                  </span>
                  <span>·</span>
                  <span>{ts}</span>
                  {intent && (
                    <span
                      className={`rounded-md px-1.5 py-0.5 font-mono text-[10px] font-semibold ${
                        isCustomer
                          ? 'bg-slate-100 text-slate-600'
                          : 'bg-white/15 text-white'
                      }`}
                    >
                      {intent}
                    </span>
                  )}
                </div>
                <p className="whitespace-pre-wrap text-[13.5px] leading-relaxed">
                  {entry.summary}
                </p>
              </div>
            </div>
          );
        }

        const isOps = entry.source === 'ops_event';
        const isOpRecord = entry.source === 'tms_operation';
        const Icon = isOps ? ShieldAlert : isOpRecord ? Wrench : Truck;
        const cardStyle = isOps
          ? 'border-amber-200/80 bg-amber-50/70 text-amber-950'
          : isOpRecord
            ? 'border-slate-200/90 bg-slate-50 text-slate-800'
            : 'border-teal-200/70 bg-teal-50/50 text-slate-900';
        const iconStyle = isOps
          ? 'bg-amber-100 text-amber-700'
          : isOpRecord
            ? 'bg-slate-200/80 text-slate-700'
            : 'bg-teal-100/90 text-teal-700';

        const operatorId =
          typeof entry.metadata?.operator_id === 'string'
            ? entry.metadata.operator_id
            : null;
        const errCategory =
          typeof entry.metadata?.error_category === 'string'
            ? entry.metadata.error_category
            : null;

        return (
          <div
            key={`${entry.source}-${idx}`}
            className={`flex items-start gap-3 rounded-xl border px-4 py-3 text-xs ${cardStyle}`}
          >
            <div className={`mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-lg ${iconStyle}`}>
              <Icon className="h-3.5 w-3.5" />
            </div>
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-semibold">
                  {isOps
                    ? `Ops Event: ${entry.event_type}`
                    : isOpRecord
                      ? `TMS Operation: ${entry.event_type}`
                      : `TMS Event: ${entry.event_type.replace(/_/g, ' ')}`}
                </span>
                {entry.status && !isOps && <StatusBadge value={entry.status} />}
                {operatorId && (
                  <span className="rounded-md bg-white/80 px-1.5 py-0.5 font-mono text-[10px] font-medium text-amber-900 ring-1 ring-inset ring-amber-200">
                    {operatorId}
                  </span>
                )}
                {errCategory && (
                  <span className="rounded-md bg-rose-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-rose-700">
                    {errCategory}
                  </span>
                )}
                <span className="ml-auto text-[11px] opacity-65">{ts}</span>
              </div>
              <p className="mt-0.5 text-[12px] leading-relaxed opacity-80">
                {entry.summary}
              </p>
            </div>
          </div>
        );
      })}
    </div>
  );
}
