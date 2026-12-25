import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  AlertTriangle,
  ArrowLeft,
  Bot,
  CheckCheck,
  Info,
  RotateCcw,
  Send,
  ShieldCheck,
  Truck,
} from 'lucide-react';
import { ApiError, opsApi } from '../api/opsClient.js';

function getNextValidDeliveryDate() {
  // Next valid date in IST (skip Sunday, weekday 0 in JS).
  const now = new Date();
  const istMs = now.getTime() + 5.5 * 60 * 60 * 1000;
  const d = new Date(istMs);
  d.setUTCDate(d.getUTCDate() + 1);
  if (d.getUTCDay() === 0) {
    d.setUTCDate(d.getUTCDate() + 1);
  }
  return d.toISOString().slice(0, 10);
}

function nowTime() {
  return new Date().toLocaleTimeString(undefined, {
    hour: '2-digit',
    minute: '2-digit',
  });
}

function makeUuid() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return `demo-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`;
}

const INITIAL_GREETING = {
  id: 'greet-1',
  sender: 'agent',
  text: "Hi! We couldn't complete delivery for your Cash-on-Delivery order today because you were unavailable. How would you like to proceed?",
  time: nowTime(),
  intent: null,
};

const QUICK_REPLIES_BY_STAGE = {
  greeting: ['I was not at home today. Please deliver tomorrow.', 'STOP'],
  collecting_slot: ['Tomorrow afternoon, please.', 'Tomorrow morning, please.'],
  awaiting_confirmation: ['Yes, correct.', 'No, cancel this request.'],
  completed: [],
  opted_out: [],
};

export function CustomerChatDemoPage() {
  const [mode, setMode] = useState('simulated'); // 'simulated' | 'live'
  const [messages, setMessages] = useState([INITIAL_GREETING]);
  const [input, setInput] = useState('');
  const [typing, setTyping] = useState(false);
  const [stage, setStage] = useState('greeting');
  const [statusLabel, setStatusLabel] = useState('active');
  const [pendingDate] = useState(() => getNextValidDeliveryDate());
  const [pendingSlot, setPendingSlot] = useState(null);
  const [liveConvId, setLiveConvId] = useState(null);
  const [liveCustomerToken, setLiveCustomerToken] = useState('');
  const [lastFailedMsg, setLastFailedMsg] = useState(null);
  const [errorBanner, setErrorBanner] = useState(null);
  const [demoStatus, setDemoStatus] = useState({
    llm_configured: false,
    mock_tms: false,
    checked: false,
  });

  const endRef = useRef(null);

  useEffect(() => {
    let active = true;
    opsApi
      .getDemoStatus()
      .then((res) => {
        if (active && res) {
          setDemoStatus({
            llm_configured: Boolean(res.llm_configured),
            mock_tms: Boolean(res.mock_tms),
            checked: true,
          });
        }
      })
      .catch(() => {
        if (active) {
          setDemoStatus((prev) => ({ ...prev, checked: true }));
        }
      });
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, typing]);

  function resetDemo(nextMode = mode) {
    setMode(nextMode);
    setMessages([{ ...INITIAL_GREETING, id: makeUuid(), time: nowTime() }]);
    setInput('');
    setTyping(false);
    setStage('greeting');
    setStatusLabel('active');
    setPendingSlot(null);
    setLiveConvId(null);
    setLiveCustomerToken('');
    setLastFailedMsg(null);
    setErrorBanner(null);
  }

  function appendMessage(msg) {
    setMessages((prev) => [...prev, { ...msg, id: msg.id || makeUuid(), time: nowTime() }]);
  }

  async function processSimulated(text) {
    const lower = text.trim().toLowerCase();
    setTyping(true);
    await new Promise((r) => window.setTimeout(r, 550));
    setTyping(false);

    if (/^stop\b|unsubscribe|opt[\s-]?out/.test(lower)) {
      setStage('opted_out');
      setStatusLabel('closed');
      appendMessage({
        sender: 'agent',
        intent: 'OPT_OUT',
        text: 'You have been opted out. You will not receive further messages about this delivery. (Simulated preview — no live TMS POST was sent.)',
      });
      return;
    }

    if (stage === 'opted_out') {
      appendMessage({
        sender: 'agent',
        intent: 'OPT_OUT',
        text: 'You have already opted out of messages for this shipment.',
      });
      return;
    }

    if (stage === 'awaiting_confirmation') {
      if (/\b(yes|confirm|correct|haan|ha|ok)\b/.test(lower) && !/\b(no|cancel|wrong)\b/.test(lower)) {
        setStage('completed');
        setStatusLabel('resolved');
        appendMessage({
          sender: 'agent',
          intent: 'FUTURE_DELIVERY_REQUESTED',
          text: `Your reattempt request for ${pendingDate} (${pendingSlot || 'afternoon'}) is ready to submit.\n\nSIMULATED OUTCOME: No live TMS POST was executed in demo mode. In production, TMSService submits POST /v1/shipments/{awb}/reattempt with a persisted Idempotency-Key.`,
          outcomeBadge: 'SIMULATED PREVIEW · NO LIVE TMS WRITE',
        });
        return;
      }
      if (/\b(no|nope|cancel|wrong|nahi)\b/.test(lower)) {
        setStage('greeting');
        setPendingSlot(null);
        setStatusLabel('active');
        appendMessage({
          sender: 'agent',
          intent: 'UNCLEAR',
          text: 'Okay, I did not submit that change. How would you like to proceed with your delivery?',
        });
        return;
      }
      appendMessage({
        sender: 'agent',
        intent: 'UNCLEAR',
        text: "Please reply 'Yes, correct' to confirm the proposed reattempt, or 'No' to cancel.",
      });
      return;
    }

    const slotMatch = lower.match(/\b(morning|afternoon|evening)\b/);
    if (slotMatch) {
      const chosenSlot = slotMatch[1];
      setPendingSlot(chosenSlot);
      setStage('awaiting_confirmation');
      appendMessage({
        sender: 'agent',
        intent: 'FUTURE_DELIVERY_REQUESTED',
        text: `Got it! I validated ${pendingDate} (today to +3 days IST, excluding Sunday) and the ${chosenSlot} slot.\n\nPlease confirm: shall we request a reattempt on ${pendingDate} (${chosenSlot})? Reply 'Yes, correct' to confirm.`,
      });
      return;
    }

    if (lower.includes('tomorrow') || lower.includes('not at home') || lower.includes('deliver')) {
      setStage('collecting_slot');
      appendMessage({
        sender: 'agent',
        intent: 'FUTURE_DELIVERY_REQUESTED',
        text: 'I can help reschedule your delivery. Please share your preferred date (today to +3 days, excluding Sunday) and time slot: morning, afternoon, or evening.',
      });
      return;
    }

    appendMessage({
      sender: 'agent',
      intent: 'UNCLEAR',
      text: 'I want to make sure I understood correctly. Would you like to reschedule delivery, update your address, switch to online payment, or request a return?',
    });
  }

  async function processLive(text, retryClientMessageId = null) {
    setErrorBanner(null);
    setTyping(true);
    const clientMessageId = retryClientMessageId || makeUuid();
    try {
      let convId = liveConvId;
      let customerToken = liveCustomerToken;
      if (!convId) {
        const { conversation, customerToken: issued } = await opsApi.bootstrapCustomerSession({
          awb: 'DLVDEMO001',
          ndr_reason: 'CUSTOMER_NOT_REACHABLE',
          customer_language: 'en',
        });
        convId = conversation.conversation_id;
        customerToken = issued || '';
        setLiveConvId(convId);
        setLiveCustomerToken(customerToken);
      }
      const res = await opsApi.sendCustomerMessage(
        convId,
        {
          text,
          client_message_id: clientMessageId,
        },
        customerToken,
      );
      setLastFailedMsg(null);
      setStage(res.workflow_stage || 'collecting');
      setStatusLabel(res.conversation_status || 'active');
      appendMessage({
        sender: 'agent',
        intent: res.detected_intent,
        text: res.agent_reply,
        outcomeBadge: res.action_result
          ? `${demoStatus.mock_tms ? 'MOCK TMS · ' : ''}${res.action_result.tool_executed || 'action'} · ${
              res.action_result.tms_result_status || res.action_result.status || 'recorded'
            }`
          : null,
      });
    } catch (err) {
      setLastFailedMsg({ text, clientMessageId });
      const msg =
        err instanceof ApiError
          ? `${err.message} (HTTP ${err.status}, ${err.code}). Your message may be saved as pending if the LLM quota is exhausted.`
          : 'Unable to reach the backend conversation API.';
      setErrorBanner(msg);
    } finally {
      setTyping(false);
    }
  }

  async function handleSend(textOverride) {
    const cleaned = (textOverride ?? input).trim();
    if (!cleaned || typing) return;
    setInput('');
    setErrorBanner(null);
    appendMessage({ sender: 'customer', text: cleaned });
    if (mode === 'simulated') {
      await processSimulated(cleaned);
    } else {
      await processLive(cleaned);
    }
  }

  const quickReplies =
    mode === 'simulated' ? QUICK_REPLIES_BY_STAGE[stage] || [] : [];

  return (
    <div className="min-h-screen bg-slate-100">
      {/* Compact top navigation bar back to internal console */}
      <div className="border-b border-slate-200 bg-white px-4 py-2.5 sm:px-6">
        <div className="mx-auto flex max-w-4xl flex-wrap items-center justify-between gap-2">
          <Link
            to="/"
            className="inline-flex items-center gap-1.5 text-xs font-medium text-slate-600 hover:text-teal-700"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            Back to Operations Console
          </Link>

          <div className="flex items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50 p-1 text-xs">
            <button
              type="button"
              onClick={() => resetDemo('simulated')}
              className={`rounded-md px-2.5 py-1 font-medium transition ${
                mode === 'simulated'
                  ? 'bg-teal-600 text-white shadow-sm'
                  : 'text-slate-600 hover:bg-white'
              }`}
            >
              Simulated Demo
            </button>
            <button
              type="button"
              onClick={() => resetDemo('live')}
              className={`rounded-md px-2.5 py-1 font-medium transition ${
                mode === 'live'
                  ? 'bg-teal-600 text-white shadow-sm'
                  : 'text-slate-600 hover:bg-white'
              }`}
            >
              Live Backend API
            </button>
          </div>
        </div>
      </div>

      {/* Distinct environment banner */}
      <div className="mx-auto max-w-lg px-4 pt-4">
        <div className="flex items-start gap-2 rounded-xl border border-amber-200 bg-amber-50 px-3.5 py-2.5 text-xs text-amber-900">
          <Info className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
          <div>
            <strong>
              {mode === 'simulated'
                ? 'Simulated Customer Preview'
                : demoStatus.mock_tms
                  ? 'Live AI · Mock TMS Mode'
                  : 'Live Backend Conversation Mode'}
            </strong>{' '}
            — Not a live WhatsApp integration.{' '}
            {mode === 'simulated'
              ? 'Local browser preview only — does not call the backend, Gemini, or TMS.'
              : demoStatus.mock_tms
                ? 'Calls the real FastAPI workflow and configured Gemini/OpenAI-compatible LLM. TMS reads and writes use in-process MOCK TMS (zero live TMS POSTs).'
                : 'Calls /api/v1/conversations directly using the configured backend LLM and TMS integration. Writes only occur after explicit customer confirmation.'}
          </div>
        </div>
      </div>

      {/* Mobile-friendly customer messaging card */}
      <div className="mx-auto flex max-w-lg flex-col px-4 py-4">
        <div className="surface-elevated flex h-[640px] flex-col overflow-hidden rounded-3xl">
          {/* Chat Header */}
          <header className="flex items-center justify-between border-b border-slate-100 bg-white px-5 py-3.5">
            <div className="flex items-center gap-3">
              <div className="flex h-10 w-10 items-center justify-center rounded-2xl bg-teal-700 text-white shadow-sm">
                <Truck className="h-5 w-5" />
              </div>
              <div>
                <h1 className="text-sm font-semibold leading-tight text-slate-900">
                  Dellivery Support
                </h1>
                <p className="mt-0.5 flex items-center gap-1.5 text-[11px] font-medium text-slate-500">
                  <span className="inline-block h-1.5 w-1.5 rounded-full bg-emerald-500" />
                  AI Delivery Assistant · {statusLabel}
                </p>
              </div>
            </div>
            <button
              type="button"
              onClick={() => resetDemo(mode)}
              title="Restart demo conversation"
              className="rounded-xl border border-slate-200 bg-slate-50 p-2 text-slate-500 transition hover:bg-slate-100 hover:text-slate-800"
            >
              <RotateCcw className="h-3.5 w-3.5" />
            </button>
          </header>

          {/* Subtle status strip */}
          <div className="flex items-center justify-between border-b border-slate-100 bg-slate-50/70 px-5 py-2 text-[11px] text-slate-500">
            <span className="inline-flex items-center gap-1.5">
              <ShieldCheck className="h-3.5 w-3.5 text-teal-600" />
              Stage: <strong className="font-mono text-slate-800">{stage}</strong>
            </span>
            <span className="flex items-center gap-2">
              {mode === 'live' && liveConvId && (
                <Link
                  to={`/conversations/${encodeURIComponent(liveConvId)}`}
                  className="text-[10px] font-semibold text-teal-700 hover:underline"
                >
                  Open in Ops Console ↗
                </Link>
              )}
              <span className="rounded-full bg-white px-2 py-0.5 font-mono text-[10px] font-medium text-slate-500 ring-1 ring-inset ring-slate-200/80">
                {mode === 'live' && liveConvId
                  ? liveConvId.slice(0, 12)
                  : mode === 'live'
                    ? demoStatus.mock_tms
                      ? 'MOCK-TMS'
                      : 'LIVE-API'
                    : 'PREVIEW'}
              </span>
            </span>
          </div>

          {/* Messages area */}
          <div className="flex-1 space-y-3.5 overflow-y-auto bg-[#f6f8f7] p-5">
            {messages.map((msg) => {
              const isCustomer = msg.sender === 'customer';
              return (
                <div
                  key={msg.id}
                  className={`flex ${isCustomer ? 'justify-end' : 'justify-start'}`}
                >
                  <div
                    className={`max-w-[85%] rounded-2xl px-3.5 py-2.5 text-sm shadow-sm ${
                      isCustomer
                        ? 'rounded-br-sm bg-teal-600 text-white'
                        : 'rounded-bl-sm border border-slate-200/80 bg-white text-slate-800'
                    }`}
                  >
                    {!isCustomer && (
                      <div className="mb-1 flex items-center gap-1.5 text-[10px] font-semibold uppercase tracking-wide text-slate-400">
                        <Bot className="h-3 w-3 text-emerald-600" />
                        <span>Dellivery AI</span>
                        {msg.intent && (
                          <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[9px] text-slate-600">
                            {msg.intent}
                          </span>
                        )}
                      </div>
                    )}
                    <p className="whitespace-pre-wrap leading-relaxed">{msg.text}</p>
                    {msg.outcomeBadge && (
                      <div className="mt-2 inline-block rounded-full bg-amber-100 px-2 py-0.5 text-[10px] font-semibold text-amber-800">
                        {msg.outcomeBadge}
                      </div>
                    )}
                    <div
                      className={`mt-1 flex items-center justify-end gap-1 text-[10px] ${
                        isCustomer ? 'text-teal-50/90' : 'text-slate-400'
                      }`}
                    >
                      <span>{msg.time}</span>
                      {isCustomer && <CheckCheck className="h-3 w-3" />}
                    </div>
                  </div>
                </div>
              );
            })}

            {typing && (
              <div className="flex justify-start">
                <div className="inline-flex items-center gap-1.5 rounded-2xl rounded-bl-sm border border-slate-200 bg-white px-4 py-2.5 text-xs text-slate-500 shadow-sm">
                  <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-slate-400" />
                  <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-slate-400 [animation-delay:120ms]" />
                  <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-slate-400 [animation-delay:240ms]" />
                  <span className="ml-1">Assistant is typing...</span>
                </div>
              </div>
            )}

            {errorBanner && (
              <div
                role="alert"
                className="flex flex-col gap-2 rounded-xl border border-red-200 bg-red-50 p-3 text-xs text-red-800"
              >
                <div className="flex items-start gap-2">
                  <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                  <span>{errorBanner}</span>
                </div>
                {lastFailedMsg && (
                  <button
                    type="button"
                    onClick={() =>
                      void processLive(lastFailedMsg.text, lastFailedMsg.clientMessageId)
                    }
                    className="self-start rounded-lg bg-red-700 px-2.5 py-1 text-[11px] font-medium text-white hover:bg-red-800"
                  >
                    Retry same message safely
                  </button>
                )}
              </div>
            )}

            <div ref={endRef} />
          </div>

          {/* Quick reply chips for guided demo */}
          {quickReplies.length > 0 && (
            <div className="flex flex-wrap gap-1.5 border-t border-slate-200 bg-slate-50 px-3 py-2">
              {quickReplies.map((qr) => (
                <button
                  key={qr}
                  type="button"
                  disabled={typing}
                  onClick={() => void handleSend(qr)}
                  className="rounded-full border border-teal-200 bg-white px-3 py-1 text-xs font-medium text-teal-700 transition hover:bg-teal-50 disabled:opacity-50"
                >
                  {qr}
                </button>
              ))}
            </div>
          )}

          {/* Composer */}
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void handleSend();
            }}
            className="flex items-center gap-2 border-t border-slate-200 bg-white px-3 py-2.5"
          >
            <input
              type="text"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              disabled={typing || stage === 'opted_out'}
              placeholder={
                stage === 'opted_out'
                  ? 'Opted out (STOP received)'
                  : 'Type a customer message...'
              }
              maxLength={4000}
              className="flex-1 rounded-full border border-slate-300 bg-slate-50 px-4 py-2 text-sm focus:border-teal-500 focus:bg-white focus:outline-none focus:ring-2 focus:ring-teal-500/15 disabled:opacity-60"
            />
            <button
              type="submit"
              disabled={typing || !input.trim() || stage === 'opted_out'}
              aria-label="Send message"
              className="flex h-10 w-10 items-center justify-center rounded-full bg-teal-600 text-white transition hover:bg-teal-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              <Send className="h-4 w-4" />
            </button>
          </form>
        </div>
      </div>
    </div>
  );
}
