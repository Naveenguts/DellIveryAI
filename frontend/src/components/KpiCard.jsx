const ACCENT_MAP = {
  teal: 'bg-teal-50 text-teal-700',
  emerald: 'bg-emerald-50 text-emerald-700',
  red: 'bg-rose-50 text-rose-600',
  amber: 'bg-amber-50 text-amber-600',
  slate: 'bg-slate-100 text-slate-600',
};

export function KpiCard({
  label,
  value,
  subtitle,
  icon,
  accent = 'teal',
}) {
  return (
    <div className="surface-card flex flex-col justify-between p-5 transition hover:border-slate-300/80">
      <div className="flex items-center justify-between gap-2">
        <p className="text-[12.5px] font-medium text-slate-500">{label}</p>
        <div
          className={`flex h-8 w-8 shrink-0 items-center justify-center rounded-lg ${ACCENT_MAP[accent] || ACCENT_MAP.teal}`}
        >
          {icon}
        </div>
      </div>

      <div className="mt-4 flex items-baseline justify-between gap-2">
        <p className="tabular-nums text-[30px] font-semibold leading-none tracking-tight text-slate-900">
          {value}
        </p>
      </div>

      {subtitle && (
        <p className="mt-2.5 truncate text-[11.5px] text-slate-400">{subtitle}</p>
      )}
    </div>
  );
}
