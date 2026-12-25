import { createContext, useContext, useEffect, useState } from 'react';
import { NavLink, useLocation } from 'react-router-dom';
import {
  ArrowUpRight,
  LayoutDashboard,
  MessageCircle,
  MessageSquareText,
  Package,
  PackageSearch,
  ShieldCheck,
  UserCircle2,
} from 'lucide-react';
import { ApiError, getOperatorToken, opsApi, setOperatorToken } from '../api/opsClient.js';

const OperatorContext = createContext({
  operatorId: 'ops-1',
  setOperatorId: () => undefined,
});

export function useOperator() {
  return useContext(OperatorContext);
}

const NAV_ITEMS = [
  { to: '/', label: 'Dashboard', icon: LayoutDashboard, end: true, matchPrefix: null },
  { to: '/ndrs', label: 'NDR Management', icon: PackageSearch, end: false, matchPrefix: '/ndrs' },
  { to: '/shipments/DLV14F0100000', label: 'Shipment Detail', icon: Package, end: false, matchPrefix: '/shipments' },
  { to: '/conversations', label: 'Conversations', icon: MessageSquareText, end: false, matchPrefix: '/conversations' },
];

function getBreadcrumb(pathname) {
  if (pathname === '/') return 'Overview';
  if (pathname === '/ndrs') return 'NDR Management';
  if (pathname.startsWith('/shipments/')) {
    return `NDR Management / ${decodeURIComponent(pathname.replace('/shipments/', ''))}`;
  }
  if (pathname === '/conversations') return 'Conversations';
  if (pathname.startsWith('/conversations/')) {
    return `Conversations / ${decodeURIComponent(pathname.replace('/conversations/', ''))}`;
  }
  return 'Console';
}

export function Layout({ children }) {
  const location = useLocation();
  const [operatorId, setOperatorId] = useState(() => {
    try {
      return window.localStorage.getItem('dellivery_operator_id') || 'ops-1';
    } catch {
      return 'ops-1';
    }
  });
  const [healthState, setHealthState] = useState('checking');

  useEffect(() => {
    try {
      if (operatorId.trim()) {
        window.localStorage.setItem('dellivery_operator_id', operatorId.trim());
      }
    } catch {
      // Ignore storage restrictions.
    }
  }, [operatorId]);

  useEffect(() => {
    let active = true;
    opsApi
      .getHealth()
      .then(() => {
        if (active) setHealthState('online');
      })
      .catch(() => {
        if (active) setHealthState('offline');
      });
    return () => {
      active = false;
    };
  }, []);

  const [operatorRole, setOperatorRole] = useState(null);
  const [authEnforced, setAuthEnforced] = useState(false);
  const [tokenInput, setTokenInput] = useState('');
  const [hasToken, setHasToken] = useState(() => Boolean(getOperatorToken()));
  const [authStatusMsg, setAuthStatusMsg] = useState(null);

  async function refreshIdentity() {
    try {
      const me = await opsApi.getMe();
      setOperatorRole(me.role || null);
      setAuthEnforced(Boolean(me.auth_enforced));
      if (me.auth_enforced && me.operator_id) {
        setOperatorId(me.operator_id);
      }
      setAuthStatusMsg(null);
    } catch (err) {
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
        setOperatorRole(null);
        setAuthEnforced(true);
        setAuthStatusMsg('Sign in with a valid operator token.');
      }
    }
  }

  useEffect(() => {
    void refreshIdentity();
  }, [hasToken]);

  function handleSaveToken() {
    const cleaned = tokenInput.trim();
    if (!cleaned) return;
    setOperatorToken(cleaned);
    setTokenInput('');
    setHasToken(true);
  }

  function handleLogout() {
    setOperatorToken('');
    setTokenInput('');
    setHasToken(false);
    setOperatorRole(null);
    setAuthStatusMsg('Signed out.');
  }

  const breadcrumb = getBreadcrumb(location.pathname);

  return (
    <OperatorContext.Provider value={{ operatorId, setOperatorId, operatorRole, authEnforced }}>
      <div className="min-h-screen bg-[#f4f6f5] text-slate-900 lg:flex">
        {/* Enterprise light sidebar */}
        <aside className="flex w-full shrink-0 flex-col border-b border-slate-200/80 bg-white lg:sticky lg:top-0 lg:h-screen lg:w-64 lg:border-b-0 lg:border-r">
          <div className="flex items-center gap-3 px-5 py-5">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-teal-700 text-white shadow-sm">
              <ShieldCheck className="h-5 w-5" />
            </div>
            <div className="min-w-0">
              <p className="truncate text-[14px] font-bold tracking-tight text-slate-900">
                Dellivery Rescue
              </p>
              <p className="text-[11px] font-medium text-slate-400">
                AI Operations Platform
              </p>
            </div>
          </div>

          <nav className="flex gap-1 overflow-x-auto px-3 pb-3 lg:flex-1 lg:flex-col lg:gap-0.5 lg:pb-0">
            <p className="hidden px-3 pb-2 pt-2 text-[10px] font-semibold uppercase tracking-widest text-slate-400 lg:block">
              Workspace
            </p>
            {NAV_ITEMS.map(({ to, label, icon: Icon, end, matchPrefix }) => {
              const isItemActive = matchPrefix
                ? location.pathname.startsWith(matchPrefix)
                : location.pathname === to;
              return (
                <NavLink
                  key={to}
                  to={to}
                  end={end}
                  className={`relative flex items-center gap-2.5 whitespace-nowrap rounded-xl px-3 py-2.5 text-[13px] font-medium transition ${
                    isItemActive
                      ? 'bg-teal-50/90 text-teal-900'
                      : 'text-slate-600 hover:bg-slate-50 hover:text-slate-900'
                  }`}
                >
                  {isItemActive && (
                    <span className="hidden lg:block absolute left-0 top-2 bottom-2 w-1 rounded-r-full bg-teal-700" />
                  )}
                  <Icon
                    className={`h-4 w-4 shrink-0 ${
                      isItemActive ? 'text-teal-700' : 'text-slate-400'
                    }`}
                  />
                  <span>{label}</span>
                </NavLink>
              );
            })}

            <div className="hidden lg:my-4 lg:block lg:border-t lg:border-slate-100" />
            <p className="hidden px-3 pb-2 text-[10px] font-semibold uppercase tracking-widest text-slate-400 lg:block">
              Experience
            </p>
            <NavLink
              to="/demo/chat"
              className="group flex items-center justify-between gap-2 whitespace-nowrap rounded-xl border border-teal-200/70 bg-teal-50/40 px-3 py-2.5 text-[13px] font-medium text-teal-800 transition hover:bg-teal-50"
            >
              <span className="flex items-center gap-2.5">
                <MessageCircle className="h-4 w-4 shrink-0 text-teal-700" />
                Customer Chat Demo
              </span>
              <ArrowUpRight className="hidden h-3.5 w-3.5 text-teal-600/70 transition group-hover:translate-x-0.5 group-hover:-translate-y-0.5 lg:block" />
            </NavLink>
          </nav>

          {/* Compact Operator Identity Card */}
          <div className="hidden p-4 lg:block">
            <div className="rounded-xl border border-slate-200/80 bg-slate-50/70 p-3">
              <div className="mb-2 flex items-center justify-between">
                <label className="flex items-center gap-1.5 text-[11px] font-semibold text-slate-700">
                  <UserCircle2 className="h-3.5 w-3.5 text-teal-700" />
                  Operator ID
                </label>
                <span className="rounded-full bg-white px-2 py-0.5 text-[9px] font-semibold uppercase tracking-wide text-slate-500 ring-1 ring-inset ring-slate-200/80">
                  Audit Tag
                </span>
              </div>
              <input
                type="text"
                value={operatorId}
                onChange={(e) => setOperatorId(e.target.value)}
                disabled={authEnforced}
                placeholder="e.g. ops-1"
                maxLength={64}
                className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 font-mono text-xs font-medium text-slate-800 placeholder-slate-400 transition focus:border-teal-600 focus:outline-none focus:ring-2 focus:ring-teal-600/15 disabled:bg-slate-100 disabled:text-slate-500"
              />
              <div className="mt-2.5 border-t border-slate-200/70 pt-2.5">
                <div className="mb-1.5 flex items-center justify-between text-[10px]">
                  <span className="font-semibold text-slate-500">Session Token</span>
                  {operatorRole && (
                    <span className="rounded bg-teal-50 px-1.5 py-0.5 font-semibold uppercase text-teal-800">
                      {operatorRole}
                    </span>
                  )}
                </div>
                {hasToken ? (
                  <button
                    type="button"
                    onClick={handleLogout}
                    className="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100"
                  >
                    Sign Out
                  </button>
                ) : (
                  <div className="flex gap-1.5">
                    <input
                      type="password"
                      value={tokenInput}
                      onChange={(e) => setTokenInput(e.target.value)}
                      placeholder="Bearer token"
                      className="min-w-0 flex-1 rounded-lg border border-slate-200 bg-white px-2 py-1 text-[11px] text-slate-800 placeholder-slate-400 focus:border-teal-600 focus:outline-none"
                    />
                    <button
                      type="button"
                      onClick={handleSaveToken}
                      className="rounded-lg bg-teal-700 px-2 py-1 text-[11px] font-medium text-white hover:bg-teal-800"
                    >
                      Use
                    </button>
                  </div>
                )}
                {authStatusMsg && (
                  <p className="mt-1 text-[10px] text-amber-700">{authStatusMsg}</p>
                )}
              </div>
            </div>
          </div>
        </aside>

        {/* Main Content Area */}
        <div className="flex min-w-0 flex-1 flex-col">
          <header className="sticky top-0 z-20 flex flex-wrap items-center justify-between gap-3 border-b border-slate-200/80 bg-white/90 px-5 py-3 backdrop-blur-md sm:px-8">
            <p className="truncate text-xs font-medium text-slate-500">
              <span className="text-slate-400">Dellivery Rescue AI</span>
              <span className="mx-2 text-slate-300">/</span>
              <span className="font-semibold text-slate-800">{breadcrumb}</span>
            </p>

            <div className="flex items-center gap-2.5">
              <div className="flex items-center gap-1.5 lg:hidden">
                <input
                  type="text"
                  value={operatorId}
                  onChange={(e) => setOperatorId(e.target.value)}
                  maxLength={64}
                  aria-label="Active Operator ID"
                  className="w-24 rounded-lg border border-slate-200 bg-slate-50 px-2 py-1 font-mono text-[11px] focus:border-teal-600 focus:outline-none"
                />
              </div>

              <span className="inline-flex items-center gap-1.5 rounded-full border border-slate-200/80 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-600 shadow-sm">
                <span
                  className={`inline-block h-1.5 w-1.5 rounded-full ${
                    healthState === 'online'
                      ? 'bg-emerald-500'
                      : healthState === 'offline'
                        ? 'bg-rose-500'
                        : 'bg-amber-400'
                  }`}
                />
                {healthState === 'online'
                  ? 'API Connected'
                  : healthState === 'offline'
                    ? 'API Offline'
                    : 'Checking API'}
              </span>
            </div>
          </header>

          <main className="mx-auto w-full max-w-[1360px] flex-1 px-5 py-6 sm:px-8 sm:py-7">
            {children}
          </main>
        </div>
      </div>
    </OperatorContext.Provider>
  );
}
