import { useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  Hand,
  Lock,
  RotateCcw,
  Send,
  ShieldAlert,
} from 'lucide-react';
import { ApiError, opsApi } from '../api/opsClient.js';
import { ConfirmDialog } from './ConfirmDialog.jsx';
import { useOperator } from './Layout.jsx';

export function TakeoverPanel({ conversation, onUpdated }) {
  const { operatorId, operatorRole } = useOperator();
  const cleanOperatorId = operatorId.trim();
  const isViewerOnly = operatorRole === 'viewer';

  const [reason, setReason] = useState('');
  const [replyText, setReplyText] = useState('');
  const [busyAction, setBusyAction] = useState(null);
  const [feedback, setFeedback] = useState(null);
  const [pendingDialog, setPendingDialog] = useState(null);

  const isOptedOut = conversation.workflow_stage === 'opted_out';
  const isTakenOver = conversation.human_takeover;
  const ownedByOther =
    isTakenOver &&
    Boolean(conversation.takeover_owner) &&
    conversation.takeover_owner !== cleanOperatorId;
  const ownedByMe = isTakenOver && !ownedByOther;

  const canEscalate = !isViewerOnly && !isOptedOut && !busyAction;
  const canTakeover =
    !isViewerOnly && !isOptedOut && !ownedByOther && !isTakenOver && Boolean(cleanOperatorId) && !busyAction;
  const canRelease = !isViewerOnly && ownedByMe && Boolean(cleanOperatorId) && !busyAction;
  const canReply = !isViewerOnly && ownedByMe && !isOptedOut && Boolean(cleanOperatorId) && !busyAction;

  async function executeDialogAction() {
    if (!pendingDialog) return;
    const { action, fn, successMsg } = pendingDialog;
    setBusyAction(action);
    setFeedback(null);
    try {
      await fn();
      setFeedback({ kind: 'ok', text: successMsg });
      setReason('');
      setPendingDialog(null);
      await onUpdated();
    } catch (err) {
      const msg =
        err instanceof ApiError
          ? `${err.message} (${err.code})`
          : err instanceof Error
            ? err.message
            : 'Operation failed.';
      setFeedback({ kind: 'err', text: msg });
      setPendingDialog(null);
    } finally {
      setBusyAction(null);
    }
  }

  async function handleReplySubmit(e) {
    e.preventDefault();
    const cleaned = replyText.trim();
    if (!cleaned || !canReply) return;
    setBusyAction('reply');
    setFeedback(null);
    try {
      await opsApi.replyConversation(conversation.conversation_id, {
        operator_id: cleanOperatorId,
        text: cleaned,
      });
      setReplyText('');
      setFeedback({ kind: 'ok', text: 'Operator reply saved to conversation timeline.' });
      await onUpdated();
    } catch (err) {
      const msg =
        err instanceof ApiError
          ? `${err.message} (${err.code})`
          : err instanceof Error
            ? err.message
            : 'Failed to send reply.';
      setFeedback({ kind: 'err', text: msg });
    } finally {
      setBusyAction(null);
    }
  }

  return (
    <>
      <div className="surface-card space-y-4 p-5">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 pb-3.5">
          <div>
            <h3 className="text-sm font-semibold text-slate-900">Human Intervention</h3>
            <p className="text-[11px] text-slate-500">
              Audit-tagged manual controls over AI workflow
            </p>
          </div>
          <span className="rounded-lg bg-slate-100 px-2 py-1 font-mono text-[11px] font-medium text-slate-600">
            {cleanOperatorId || 'no operator'}
          </span>
        </div>

        {isViewerOnly && (
          <div className="flex items-start gap-2.5 rounded-xl border border-slate-200 bg-slate-50 p-3 text-xs text-slate-700">
            <Lock className="mt-0.5 h-4 w-4 shrink-0 text-slate-500" />
            <span>
              Read-only <strong>viewer</strong> role: escalation, takeover, release, and operator replies are disabled.
            </span>
          </div>
        )}

        {isOptedOut && (
          <div className="flex items-start gap-2.5 rounded-xl border border-slate-200 bg-slate-50 p-3 text-xs text-slate-700">
            <Lock className="mt-0.5 h-4 w-4 shrink-0 text-slate-500" />
            <span>
              Customer opted out via STOP. Escalation, takeover, and replies are locked.
            </span>
          </div>
        )}

        {ownedByOther && (
          <div className="flex items-start gap-2.5 rounded-xl border border-amber-200/80 bg-amber-50 p-3 text-xs text-amber-900">
            <Lock className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
            <span>
              Owned by <strong className="font-mono">{conversation.takeover_owner}</strong>. Controls are locked for <span className="font-mono">{cleanOperatorId}</span>.
            </span>
          </div>
        )}

        {feedback && (
          <div
            role="status"
            className={`flex items-start gap-2.5 rounded-xl border p-3 text-xs ${
              feedback.kind === 'ok'
                ? 'border-emerald-200 bg-emerald-50 text-emerald-800'
                : 'border-rose-200 bg-rose-50 text-rose-800'
            }`}
          >
            {feedback.kind === 'ok' ? (
              <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" />
            ) : (
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
            )}
            <span>{feedback.text}</span>
          </div>
        )}

        <div>
          <label className="mb-1.5 block text-[11px] font-semibold uppercase tracking-wide text-slate-500">
            Reason / Handoff Note (PII-free)
          </label>
          <input
            type="text"
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            maxLength={240}
            disabled={isOptedOut}
            placeholder="e.g. Customer requested manual callback"
            className="w-full rounded-xl border border-slate-200 bg-slate-50/60 px-3 py-2 text-xs text-slate-800 placeholder-slate-400 transition focus:border-teal-600 focus:bg-white focus:outline-none focus:ring-2 focus:ring-teal-600/15 disabled:bg-slate-100"
          />
        </div>

        <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
          <button
            type="button"
            disabled={!canEscalate}
            onClick={() =>
              setPendingDialog({
                action: 'escalate',
                title: 'Escalate Conversation?',
                description: 'Flags this conversation for manual operations attention.',
                confirmLabel: 'Escalate',
                tone: 'danger',
                fn: () =>
                  opsApi.escalateConversation(conversation.conversation_id, {
                    operator_id: cleanOperatorId || undefined,
                    reason: reason.trim() || undefined,
                  }),
                successMsg: 'Conversation escalated for manual attention.',
              })
            }
            className="inline-flex items-center justify-center gap-1.5 rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs font-semibold text-rose-700 transition hover:bg-rose-100 disabled:cursor-not-allowed disabled:opacity-45"
          >
            <ShieldAlert className="h-3.5 w-3.5" />
            Escalate
          </button>

          <button
            type="button"
            disabled={!canTakeover}
            onClick={() =>
              setPendingDialog({
                action: 'takeover',
                title: 'Activate Human Takeover?',
                description: `Take ownership as "${cleanOperatorId}". Automatic AI replies and automatic TMS writes will pause until released.`,
                confirmLabel: 'Take Over',
                tone: 'default',
                fn: () =>
                  opsApi.takeoverConversation(conversation.conversation_id, {
                    operator_id: cleanOperatorId,
                    reason: reason.trim() || undefined,
                  }),
                successMsg: 'Human takeover activated. AI replies and automatic TMS writes are paused.',
              })
            }
            className="inline-flex items-center justify-center gap-1.5 rounded-xl bg-slate-900 px-3 py-2 text-xs font-semibold text-white transition hover:bg-slate-800 disabled:cursor-not-allowed disabled:opacity-45"
          >
            <Hand className="h-3.5 w-3.5" />
            Take Over
          </button>

          <button
            type="button"
            disabled={!canRelease}
            onClick={() =>
              setPendingDialog({
                action: 'release',
                title: 'Release Back to AI?',
                description: 'Pending TMS writes will NOT be executed automatically when releasing ownership.',
                confirmLabel: 'Release',
                tone: 'default',
                fn: () =>
                  opsApi.releaseConversation(conversation.conversation_id, {
                    operator_id: cleanOperatorId,
                    note: reason.trim() || undefined,
                  }),
                successMsg: 'Released back to AI. No pending TMS write was executed.',
              })
            }
            className="inline-flex items-center justify-center gap-1.5 rounded-xl border border-slate-200 bg-white px-3 py-2 text-xs font-semibold text-slate-700 transition hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-45"
          >
            <RotateCcw className="h-3.5 w-3.5" />
            Release
          </button>
        </div>

        <form onSubmit={handleReplySubmit} className="space-y-2.5 border-t border-slate-100 pt-4">
          <div className="flex items-center justify-between">
            <label className="text-[11px] font-semibold uppercase tracking-wide text-slate-500">
              Operator Reply
            </label>
            {!isTakenOver && (
              <span className="text-[10px] font-medium text-slate-400">
                Take over first to reply
              </span>
            )}
          </div>
          <textarea
            rows={3}
            value={replyText}
            onChange={(e) => setReplyText(e.target.value)}
            disabled={!canReply}
            maxLength={4000}
            placeholder={
              canReply
                ? 'Write a polite, promise-free reply to the customer...'
                : 'Disabled until you take over this conversation.'
            }
            className="w-full resize-none rounded-xl border border-slate-200 bg-slate-50/60 px-3 py-2.5 text-sm text-slate-800 placeholder-slate-400 transition focus:border-teal-600 focus:bg-white focus:outline-none focus:ring-2 focus:ring-teal-600/15 disabled:bg-slate-100"
          />
          <div className="flex items-center justify-between gap-2">
            <p className="text-[11px] text-slate-400">
              Persisted in timeline · Zero TMS writes
            </p>
            <button
              type="submit"
              disabled={!canReply || !replyText.trim()}
              className="inline-flex items-center gap-1.5 rounded-xl bg-teal-700 px-4 py-2 text-xs font-semibold text-white transition hover:bg-teal-800 disabled:cursor-not-allowed disabled:opacity-45"
            >
              <Send className="h-3.5 w-3.5" />
              {busyAction === 'reply' ? 'Sending...' : 'Send Reply'}
            </button>
          </div>
        </form>
      </div>

      <ConfirmDialog
        open={Boolean(pendingDialog)}
        title={pendingDialog?.title || ''}
        description={pendingDialog?.description || ''}
        confirmLabel={pendingDialog?.confirmLabel || 'Confirm'}
        tone={pendingDialog?.tone || 'default'}
        busy={Boolean(busyAction)}
        onConfirm={() => void executeDialogAction()}
        onCancel={() => setPendingDialog(null)}
      />
    </>
  );
}
