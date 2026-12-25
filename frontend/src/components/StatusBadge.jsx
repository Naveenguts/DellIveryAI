const BADGE_CONFIG = {
  RESCUED: { bg: 'bg-emerald-50 text-emerald-800 ring-emerald-200/80', dot: 'bg-emerald-500' },
  RESCHEDULED: { bg: 'bg-emerald-50 text-emerald-800 ring-emerald-200/80', dot: 'bg-emerald-500' },
  SUCCEEDED: { bg: 'bg-emerald-50 text-emerald-800 ring-emerald-200/80', dot: 'bg-emerald-500' },
  RESOLVED: { bg: 'bg-emerald-50 text-emerald-800 ring-emerald-200/80', dot: 'bg-emerald-500' },
  CHAT_RESOLVED: { bg: 'bg-emerald-50 text-emerald-800 ring-emerald-200/80', dot: 'bg-emerald-500' },
  PREPAID: { bg: 'bg-emerald-50 text-emerald-800 ring-emerald-200/80', dot: 'bg-emerald-500' },

  PREPAID_PENDING: { bg: 'bg-amber-50 text-amber-800 ring-amber-200/80', dot: 'bg-amber-500' },
  PENDING: { bg: 'bg-amber-50 text-amber-800 ring-amber-200/80', dot: 'bg-amber-500' },
  UNCERTAIN_OPERATION: { bg: 'bg-orange-50 text-orange-800 ring-orange-200/80', dot: 'bg-orange-500' },
  HUMAN_TAKEOVER: { bg: 'bg-slate-900 text-white ring-slate-900', dot: 'bg-emerald-400' },
  ESCALATED: { bg: 'bg-rose-50 text-rose-700 ring-rose-200/80', dot: 'bg-rose-500' },
  CHAT_ESCALATED: { bg: 'bg-rose-50 text-rose-700 ring-rose-200/80', dot: 'bg-rose-500' },

  RTO: { bg: 'bg-rose-50 text-rose-700 ring-rose-200/80', dot: 'bg-rose-500' },
  RTO_CONFIRMED: { bg: 'bg-rose-50 text-rose-700 ring-rose-200/80', dot: 'bg-rose-500' },
  FAILED: { bg: 'bg-rose-50 text-rose-700 ring-rose-200/80', dot: 'bg-rose-500' },
  OPTED_OUT: { bg: 'bg-slate-100 text-slate-700 ring-slate-300/80', dot: 'bg-slate-500' },
  CLOSED: { bg: 'bg-slate-100 text-slate-600 ring-slate-200/80', dot: 'bg-slate-400' },
  CHAT_CLOSED: { bg: 'bg-slate-100 text-slate-600 ring-slate-200/80', dot: 'bg-slate-400' },

  NDR: { bg: 'bg-teal-50 text-teal-800 ring-teal-200/80', dot: 'bg-teal-500' },
  ACTIVE: { bg: 'bg-teal-50 text-teal-800 ring-teal-200/80', dot: 'bg-teal-500' },
  CHAT_ACTIVE: { bg: 'bg-teal-50 text-teal-800 ring-teal-200/80', dot: 'bg-teal-500' },
};

const FRIENDLY_LABELS = {
  CUSTOMER_NOT_REACHABLE: 'Not Reachable',
  ADDRESS_ISSUE: 'Address Issue',
  COD_NOT_READY: 'COD Not Ready',
  CUSTOMER_REFUSED: 'Customer Refused',
  FUTURE_DELIVERY_REQUESTED: 'Future Delivery',
  PREPAID_PENDING: 'Prepaid Pending',
  UNCERTAIN_OPERATION: 'Uncertain Write',
  HUMAN_TAKEOVER: 'Human Takeover',
  RTO_CONFIRMED: 'RTO Confirmed',
  OPTED_OUT: 'Opted Out',
  CHAT_ACTIVE: 'Active',
  CHAT_RESOLVED: 'Resolved',
  CHAT_ESCALATED: 'Escalated',
  CHAT_CLOSED: 'Closed',
};

export function formatReasonLabel(reason) {
  if (!reason) return 'Unknown';
  return FRIENDLY_LABELS[reason.toUpperCase()] ?? reason.replace(/_/g, ' ');
}

export function StatusBadge({ value }) {
  const key = String(value || '').toUpperCase();
  const cfg = BADGE_CONFIG[key] ?? {
    bg: 'bg-slate-100 text-slate-700 ring-slate-200/80',
    dot: 'bg-slate-400',
  };
  const label = FRIENDLY_LABELS[key] ?? String(value || '').replace(/_/g, ' ');
  return (
    <span
      className={`inline-flex items-center gap-1.5 whitespace-nowrap rounded-full px-2.5 py-0.5 text-[11px] font-medium ring-1 ring-inset ${cfg.bg}`}
    >
      <span className={`h-1.5 w-1.5 rounded-full ${cfg.dot}`} />
      {label}
    </span>
  );
}
