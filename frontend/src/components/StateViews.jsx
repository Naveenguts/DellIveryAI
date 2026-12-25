import { AlertCircle, Inbox, Loader2, RefreshCw } from 'lucide-react';
import { ApiError } from '../api/opsClient.js';

export function LoadingState({ label = 'Loading live operations data...' }) {
  return (
    <div className="surface-card flex flex-col items-center justify-center py-14 px-6 text-slate-500">
      <div className="mb-3 flex h-10 w-10 items-center justify-center rounded-xl bg-teal-50 ring-1 ring-inset ring-teal-200/70">
        <Loader2 className="h-5 w-5 animate-spin text-teal-700" />
      </div>
      <p className="text-sm font-medium text-slate-700">{label}</p>
      <p className="mt-1 text-xs text-slate-400">
        Respecting TMS rate limits and data-freshness checks
      </p>
    </div>
  );
}

export function DashboardSkeleton() {
  return (
    <div className="space-y-6" aria-label="Loading dashboard metrics">
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-5">
        {Array.from({ length: 5 }).map((_, i) => (
          <div key={i} className="surface-card p-5">
            <div className="flex items-start justify-between">
              <div className="space-y-3">
                <div className="skeleton h-3 w-20" />
                <div className="skeleton h-8 w-24" />
                <div className="skeleton h-3 w-32" />
              </div>
              <div className="skeleton h-10 w-10 rounded-xl" />
            </div>
          </div>
        ))}
      </div>
      <div className="surface-card p-5">
        <div className="skeleton mb-4 h-4 w-48" />
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
          {Array.from({ length: 6 }).map((_, i) => (
            <div key={i} className="rounded-xl bg-slate-50 p-3.5 space-y-2">
              <div className="skeleton h-3 w-16" />
              <div className="skeleton h-6 w-12" />
              <div className="skeleton h-1.5 w-full" />
            </div>
          ))}
        </div>
      </div>
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        {Array.from({ length: 2 }).map((_, i) => (
          <div key={i} className="surface-card p-5 space-y-3">
            <div className="skeleton h-4 w-44" />
            {Array.from({ length: 5 }).map((__, j) => (
              <div key={j} className="space-y-1.5">
                <div className="flex justify-between">
                  <div className="skeleton h-3 w-28" />
                  <div className="skeleton h-3 w-16" />
                </div>
                <div className="skeleton h-2 w-full" />
              </div>
            ))}
          </div>
        ))}
      </div>
    </div>
  );
}

export function TableSkeleton({ rows = 7 }) {
  return (
    <div className="surface-card overflow-hidden" aria-label="Loading records">
      <div className="border-b border-slate-100 bg-slate-50/70 px-5 py-3 flex gap-6">
        {Array.from({ length: 5 }).map((_, i) => (
          <div key={i} className="skeleton h-3 w-20" />
        ))}
      </div>
      <div className="divide-y divide-slate-100">
        {Array.from({ length: rows }).map((_, i) => (
          <div key={i} className="flex items-center justify-between gap-4 px-5 py-3.5">
            <div className="skeleton h-4 w-28" />
            <div className="skeleton h-4 w-20" />
            <div className="skeleton h-4 w-24" />
            <div className="skeleton h-5 w-16 rounded-full" />
            <div className="skeleton h-4 w-12" />
          </div>
        ))}
      </div>
    </div>
  );
}

export function DetailSkeleton() {
  return (
    <div className="grid grid-cols-1 gap-6 xl:grid-cols-12" aria-label="Loading details">
      <div className="space-y-5 xl:col-span-7">
        <div className="surface-card p-6 space-y-4">
          <div className="skeleton h-5 w-40" />
          <div className="grid grid-cols-2 gap-4 sm:grid-cols-3">
            {Array.from({ length: 6 }).map((_, i) => (
              <div key={i} className="space-y-1.5">
                <div className="skeleton h-3 w-16" />
                <div className="skeleton h-4 w-24" />
              </div>
            ))}
          </div>
        </div>
        <div className="surface-card p-6 space-y-3">
          <div className="skeleton h-4 w-36" />
          <div className="skeleton h-16 w-full rounded-xl" />
          <div className="skeleton h-16 w-5/6 rounded-xl ml-auto" />
        </div>
      </div>
      <div className="space-y-5 xl:col-span-5">
        <div className="surface-card p-6 space-y-3">
          <div className="skeleton h-4 w-32" />
          <div className="skeleton h-20 w-full rounded-xl" />
          <div className="skeleton h-9 w-full rounded-xl" />
        </div>
      </div>
    </div>
  );
}

export function EmptyState({ title, description, action = null }) {
  return (
    <div className="flex flex-col items-center justify-center rounded-2xl border border-dashed border-slate-300/90 bg-white px-6 py-14 text-center">
      <div className="mb-3 flex h-11 w-11 items-center justify-center rounded-2xl bg-slate-100 text-slate-400">
        <Inbox className="h-5 w-5" />
      </div>
      <h3 className="text-sm font-semibold text-slate-800">{title}</h3>
      <p className="mt-1 max-w-sm text-xs leading-relaxed text-slate-500">
        {description}
      </p>
      {action && <div className="mt-4">{action}</div>}
    </div>
  );
}

export function ErrorState({ error, onRetry }) {
  const apiErr = error instanceof ApiError ? error : null;
  const message =
    error instanceof Error ? error.message : 'An unexpected error occurred.';

  return (
    <div
      role="alert"
      className="rounded-2xl border border-rose-200/90 bg-rose-50/80 p-5 text-rose-950 shadow-sm"
    >
      <div className="flex items-start gap-3">
        <div className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-rose-100 text-rose-600">
          <AlertCircle className="h-4 w-4" />
        </div>
        <div className="min-w-0 flex-1">
          <h3 className="text-sm font-semibold">
            {apiErr ? `Request Failed (${apiErr.code})` : 'Unable to load data'}
          </h3>
          <p className="mt-1 text-xs leading-relaxed text-rose-800">{message}</p>
          {apiErr?.requestId && (
            <p className="mt-1.5 font-mono text-[11px] text-rose-700/80">
              Request ID: {apiErr.requestId}
            </p>
          )}
          {onRetry && (
            <button
              type="button"
              onClick={onRetry}
              className="mt-3 inline-flex items-center gap-1.5 rounded-xl bg-rose-600 px-3.5 py-1.5 text-xs font-semibold text-white transition hover:bg-rose-700"
            >
              <RefreshCw className="h-3.5 w-3.5" />
              Retry Request
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
