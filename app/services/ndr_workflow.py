"""
Step 3: Deterministic NDR workflow state machine controlled strictly by Python.

Architecture:
- The LLM proposes intent, language, confidence, and extracted slot values.
- Python owns ALL validation, authorization, confirmation checks, idempotent
  operation IDs, tool execution, state transitions, and response safety checks.
- No LLM suggestion is ever treated as customer confirmation.
- No customer prompt injection can authorize a TMS write.
- All 5 writes delegate strictly through `AgentToolExecutor` -> `TMSService` ->
  `SQLiteIdempotencyStore` (existing retry, rate-limit, deadline, and fencing logic).
- Uncertain TMS outcomes (timeout, 429, 5xx, connection drop, invalid JSON) retain
  `executing_uncertain` and never retry with a new operation ID or claim completion.
- `PREPAID_PENDING` is treated strictly as payment-link initiation, never completed payment.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import logging
import re
from typing import Any
from uuid import uuid4

from fastapi import Depends

from app.core.config import get_settings
from app.core.exceptions import AppError, ValidationFailedError
from app.integrations.tms_client import DelliveryTMSClient
from app.models.agent import AgentLLMOutput, DetectedIntent
from app.models.conversation import Conversation, ConversationStatus, CustomerLanguage
from app.services.agent_service import _parse_and_validate_llm_output
from app.services.agent_tools import AgentToolExecutor, AllowedToolName
from app.services.conversation_service import ConversationService, get_conversation_service
from app.services.llm_provider import LLMProvider, SYSTEM_PROMPT, build_llm_provider
from app.services.pii_guard import build_safe_llm_context, detect_prompt_injection
from app.services.response_safety import enforce_response_safety
from app.services.tms_exceptions_compat import UNCERTAIN_TMS_ERRORS
from app.services.tms_service import (
    build_tms_service,
    validate_pincode,
    validate_reattempt_date,
    validate_reattempt_slot,
)

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))

# Whole-word/phrase STOP & opt-out recognition across en, hi, hinglish, ta.
_OPT_OUT_PATTERNS = (
    re.compile(r"(?i)^\s*stop\s*[.!]*\s*$"),
    re.compile(r"(?i)\bstop\s+(messaging|texting|sending|contacting|bhejna|message)\b"),
    re.compile(r"(?i)\b(unsubscribe|opt[\s-]?out|do\s+not\s+message|don'?t\s+message)\b"),
    re.compile(r"(?i)\bmessage\s+band\s+karo\b"),
    re.compile(r"(मैसेज\s+बंद|संदेश\s+बंद|मत\s+भेजो|रोक\s+दो)"),
    re.compile(r"(செய்தி\s+அனுப்ப\s+வேண்டாம்|நிறுத்து)"),
)

_CONFIRM_EXACT = frozenset(
    {
        "yes",
        "yes correct",
        "yes confirm",
        "confirm",
        "confirmed",
        "correct",
        "proceed",
        "please proceed",
        "ok confirm",
        "sure",
        "haan",
        "ha",
        "haan sahi hai",
        "ha sahi hai",
        "sahi hai",
        "ji haan",
        "confirm karo",
        "theek hai",
        "हाँ",
        "हाँ सही है",
        "सही है",
        "जी हाँ",
        "पुष्टि करें",
        "ஆம்",
        "ஆம் சரி",
        "சரி",
        "உறுதி",
    }
)

_REJECT_PATTERNS = (
    re.compile(r"(?i)\b(no|nope|cancel|wrong|incorrect|nahi|nahin|galat)\b"),
    re.compile(r"(?i)\b(don'?t|do\s+not|mat\s+karo|change\s+karo|not\s+correct|wrong)\b"),
    re.compile(r"(नहीं|गलत|मत\s+करो|रद्द\s+करो)"),
    re.compile(r"(இல்லை|தவறு|வேண்டாம்)"),
)

_CLEAR_REFUSAL_PATTERNS = (
    re.compile(r"(?i)\b(never\s+ordered|didn'?t\s+order|cancel\s+it|return\s+it|don'?t\s+want\s+it)\b"),
    re.compile(r"(?i)\b(order\s+hi\s+nahi\s+kiya|cancel\s+karo|wapas\s+le\s+jao|nahi\s+chahiye)\b"),
    re.compile(r"(ऑर्डर\s+नहीं\s+किया|रद्द\s+कीजिए|वापस\s+ले\s+जाइए|नहीं\s+चाहिए)"),
    re.compile(r"(ஆர்டர்\s+செய்யவில்லை|ரத்து\s+செய்யுங்கள்|திருப்பி\s+அனுப்புங்கள்|வேண்டாம்)"),
)


def _today_ist() -> date:
    return datetime.now(IST).date()


def _normalize_phrase(text: str) -> str:
    return re.sub(r"[,!.?]+", " ", text.strip().lower()).strip()


def is_opt_out_message(text: str) -> bool:
    """Detect explicit STOP / opt-out requests without matching phrases like 'bus stop'."""
    cleaned = text.strip()
    if not cleaned:
        return False
    return any(p.search(cleaned) for p in _OPT_OUT_PATTERNS)


def is_explicit_confirmation(text: str) -> bool:
    """Strict confirmation check; never accepts prompt injections, negations, or ambiguity."""
    if detect_prompt_injection(text):
        return False
    if any(p.search(text) for p in _REJECT_PATTERNS):
        return False
    normalized = " ".join(_normalize_phrase(text).split())
    return normalized in _CONFIRM_EXACT


def is_explicit_rejection(text: str) -> bool:
    """Detect clear rejection of a proposed confirmation."""
    return any(p.search(text.strip()) for p in _REJECT_PATTERNS)


def is_clear_refusal(text: str) -> bool:
    """Detect unambiguous shipment refusal (never inferred from abuse alone)."""
    return any(p.search(text.strip()) for p in _CLEAR_REFUSAL_PATTERNS)


def build_attempt_operation_id(conversation_id: str, action: str, generation: int) -> str:
    """Build a unique, deterministic, attempt-scoped operation identity."""
    return f"conv:{conversation_id}:{action}:gen-{generation}"


def _resolve_reattempt_date(extracted: dict[str, Any], today_ist: date) -> str | None:
    raw_date = extracted.get("date")
    if isinstance(raw_date, str) and raw_date.strip():
        return raw_date.strip()
    raw_offset = extracted.get("day_offset")
    if isinstance(raw_offset, int) and not isinstance(raw_offset, bool):
        return (today_ist + timedelta(days=raw_offset)).isoformat()
    raw_day = extracted.get("day")
    if isinstance(raw_day, str):
        day_lower = raw_day.strip().lower()
        if day_lower in {"today", "aaj"}:
            return today_ist.isoformat()
        if day_lower in {"tomorrow", "kal"}:
            return (today_ist + timedelta(days=1)).isoformat()
        if day_lower in {"day after tomorrow", "parso"}:
            return (today_ist + timedelta(days=2)).isoformat()
    return None


@dataclass(frozen=True)
class WorkflowTurnResult:
    """Structured result returned by `NDRWorkflowService.process_message()`."""

    conversation_id: str
    detected_intent: DetectedIntent
    detected_language: CustomerLanguage
    confidence: float
    agent_reply: str
    conversation_status: ConversationStatus
    workflow_stage: str
    tool_executed: str | None = None
    operation_id: str | None = None
    tms_result_status: str | None = None
    payment_mode: str | None = None
    safety_blocked: bool = False


class NDRWorkflowService:
    """Python-controlled deterministic state machine for all 5 NDR workflows."""

    def __init__(
        self,
        conversation_service: ConversationService,
        llm_provider: LLMProvider,
        tool_executor: AgentToolExecutor,
        *,
        confidence_threshold: float = 0.6,
        secrets_to_redact: tuple[str, ...] = (),
        today_provider: Callable[[], date] = _today_ist,
        lease_seconds: float | None = None,
    ) -> None:
        self._conversations = conversation_service
        self._llm = llm_provider
        self._tools = tool_executor
        self._confidence_threshold = confidence_threshold
        self._secrets = secrets_to_redact
        self._today_provider = today_provider
        if lease_seconds is None:
            cfg = get_settings()
            self._lease_seconds = max(
                120.0,
                float(cfg.llm_total_deadline_seconds) + float(cfg.tms_operation_timeout_seconds) + 30.0,
            )
        else:
            self._lease_seconds = max(0.05, float(lease_seconds))

    def _finish_turn(
        self,
        conversation: Conversation,
        customer_text: str,
        *,
        intent: DetectedIntent,
        language: CustomerLanguage,
        confidence: float,
        raw_reply: str,
        new_status: ConversationStatus,
        current_step: str,
        outcome: dict[str, Any],
        action_confirmed: bool = False,
        payment_completed: bool = False,
        tool_executed: str | None = None,
        operation_id: str | None = None,
        tms_result_status: str | None = None,
        payment_mode: str | None = None,
        persisted_customer_message_id: str | None = None,
        client_message_id: str | None = None,
    ) -> WorkflowTurnResult:
        safe_reply, was_blocked = enforce_response_safety(
            raw_reply,
            language,
            action_confirmed=action_confirmed,
            payment_completed=payment_completed,
        )
        if persisted_customer_message_id is None:
            self._conversations.add_customer_message(
                conversation.conversation_id,
                customer_text,
                detected_intent=intent.value,
                client_message_id=client_message_id,
            )
        else:
            self._conversations.update_message_intent(
                persisted_customer_message_id,
                intent.value,
                processing_status="completed",
            )
        self._conversations.add_agent_message(
            conversation.conversation_id,
            safe_reply,
            detected_intent=intent.value,
        )
        updated = self._conversations.update_conversation_status(
            conversation.conversation_id,
            conversation_status=new_status,
            current_step=current_step[:64],
            structured_outcome=outcome,
        )
        logger.info(
            "Workflow turn conv=%s intent=%s stage=%s status=%s tool=%s tms_status=%s safety_blocked=%s",
            conversation.conversation_id,
            intent.value,
            outcome.get("workflow_stage"),
            updated.conversation_status.value,
            tool_executed,
            tms_result_status,
            was_blocked,
        )
        return WorkflowTurnResult(
            conversation_id=updated.conversation_id,
            detected_intent=intent,
            detected_language=language,
            confidence=confidence,
            agent_reply=safe_reply,
            conversation_status=updated.conversation_status,
            workflow_stage=str(outcome.get("workflow_stage") or "collecting"),
            tool_executed=tool_executed,
            operation_id=operation_id,
            tms_result_status=tms_result_status,
            payment_mode=payment_mode,
            safety_blocked=was_blocked,
        )

    async def _execute_opt_out(
        self,
        conversation: Conversation,
        customer_text: str,
        language: CustomerLanguage,
        outcome: dict[str, Any],
        *,
        persisted_customer_message_id: str | None = None,
        client_message_id: str | None = None,
    ) -> WorkflowTurnResult:
        generation = int(outcome.get("generation", 1))
        op_id = build_attempt_operation_id(conversation.conversation_id, AllowedToolName.OPT_OUT.value, generation)
        try:
            await self._tools.opt_out(conversation.awb, operation_id=op_id)
        except UNCERTAIN_TMS_ERRORS as exc:
            new_outcome = {
                **outcome,
                "workflow_action": AllowedToolName.OPT_OUT.value,
                "workflow_stage": "executing_uncertain",
                "pending_operation_id": op_id,
                "last_tms_status": "pending",
                "last_error_code": exc.error_code if isinstance(exc, AppError) else type(exc).__name__,
            }
            return self._finish_turn(
                conversation,
                customer_text,
                intent=DetectedIntent.OPT_OUT,
                language=language,
                confidence=1.0,
                raw_reply="We received your STOP request. It is currently being processed and we will not send promotional messages.",
                new_status=ConversationStatus.ACTIVE,
                current_step="opt_out_pending_verification",
                outcome=new_outcome,
                tool_executed=AllowedToolName.OPT_OUT.value,
                operation_id=op_id,
                tms_result_status="pending",
                persisted_customer_message_id=persisted_customer_message_id,
                client_message_id=client_message_id,
            )
        except AppError as exc:
            new_outcome = {
                **outcome,
                "workflow_action": AllowedToolName.OPT_OUT.value,
                "workflow_stage": "collecting",
                "generation": generation + 1,
                "last_tms_status": "failed",
                "last_error_code": exc.error_code,
            }
            return self._finish_turn(
                conversation,
                customer_text,
                intent=DetectedIntent.OPT_OUT,
                language=language,
                confidence=1.0,
                raw_reply="We received your STOP request, but could not complete it right now. We have paused messages and escalated to ops.",
                new_status=ConversationStatus.ESCALATED,
                current_step="opt_out_escalated",
                outcome=new_outcome,
                tool_executed=AllowedToolName.OPT_OUT.value,
                operation_id=op_id,
                tms_result_status="failed",
                persisted_customer_message_id=persisted_customer_message_id,
                client_message_id=client_message_id,
            )

        new_outcome = {
            **outcome,
            "workflow_action": AllowedToolName.OPT_OUT.value,
            "workflow_stage": "opted_out",
            "pending_slots": {},
            "pending_operation_id": op_id,
            "last_tms_status": "succeeded",
        }
        replies = {
            CustomerLanguage.EN: "You have been opted out. You will not receive further messages about this delivery.",
            CustomerLanguage.HI: "आपको संदेशों से हटा दिया गया है। अब आपको आगे कोई संदेश नहीं भेजा जाएगा।",
            CustomerLanguage.HINGLISH: "Aapko messages se opt out kar diya gaya hai. Ab koi aur message nahi bheja jayega.",
            CustomerLanguage.TA: "உங்களுக்கு இனி செய்திகள் அனுப்பப்பட மாட்டாது.",
        }
        return self._finish_turn(
            conversation,
            customer_text,
            intent=DetectedIntent.OPT_OUT,
            language=language,
            confidence=1.0,
            raw_reply=replies[language],
            new_status=ConversationStatus.CLOSED,
            current_step="opted_out",
            outcome=new_outcome,
            action_confirmed=True,
            tool_executed=AllowedToolName.OPT_OUT.value,
            operation_id=op_id,
            tms_result_status="succeeded",
            persisted_customer_message_id=persisted_customer_message_id,
            client_message_id=client_message_id,
        )

    async def _execute_confirmed_action(
        self,
        conversation: Conversation,
        customer_text: str,
        language: CustomerLanguage,
        outcome: dict[str, Any],
        *,
        client_message_id: str | None = None,
    ) -> WorkflowTurnResult:
        action = str(outcome.get("workflow_action") or "")
        slots = outcome.get("pending_slots") if isinstance(outcome.get("pending_slots"), dict) else {}
        generation = int(outcome.get("generation", 1))
        op_id = str(
            outcome.get("pending_operation_id")
            or build_attempt_operation_id(conversation.conversation_id, action, generation)
        )
        intent_map = {
            AllowedToolName.SCHEDULE_REATTEMPT.value: DetectedIntent.FUTURE_DELIVERY_REQUESTED,
            AllowedToolName.UPDATE_ADDRESS.value: DetectedIntent.ADDRESS_ISSUE,
            AllowedToolName.SWITCH_TO_PREPAID.value: DetectedIntent.COD_NOT_READY,
            AllowedToolName.CONFIRM_RTO.value: DetectedIntent.CUSTOMER_REFUSED,
        }
        intent = intent_map.get(action, DetectedIntent.UNCLEAR)

        try:
            if action == AllowedToolName.SCHEDULE_REATTEMPT.value:
                result = await self._tools.schedule_reattempt(
                    conversation.awb,
                    delivery_date=slots["date"],
                    slot=slots["slot"],
                    note=slots.get("note", "Customer confirmed delivery"),
                    operation_id=op_id,
                )
                reply = f"Your reattempt request for {slots['date']} ({slots['slot']}) has been confirmed."
                new_status = ConversationStatus.RESOLVED
                payment_completed = False
                tms_payment_mode = None
            elif action == AllowedToolName.UPDATE_ADDRESS.value:
                result = await self._tools.update_address(
                    conversation.awb,
                    line1=slots["line1"],
                    landmark=slots["landmark"],
                    city=slots["city"],
                    pincode=slots["pincode"],
                    operation_id=op_id,
                )
                reply = f"Your updated address for {slots['city']} ({slots['pincode']}) has been confirmed."
                new_status = ConversationStatus.RESOLVED
                payment_completed = False
                tms_payment_mode = None
            elif action == AllowedToolName.SWITCH_TO_PREPAID.value:
                result = await self._tools.switch_to_prepaid(
                    conversation.awb,
                    operation_id=op_id,
                )
                tms_payment_mode = str(result.get("payment_mode") or "").upper()
                if tms_payment_mode == "PREPAID":
                    payment_completed = True
                    reply = "Your shipment payment mode is confirmed as prepaid."
                else:
                    # PREPAID_PENDING (or unspecified) means initiation only — never claim paid!
                    payment_completed = False
                    reply = (
                        "Your switch to prepaid has been initiated (PREPAID_PENDING). "
                        "Payment is still pending — the shipment will update after you finish paying."
                    )
                new_status = ConversationStatus.RESOLVED
            elif action == AllowedToolName.CONFIRM_RTO.value:
                result = await self._tools.confirm_rto(
                    conversation.awb,
                    reason=slots.get("reason", "Customer confirmed refusal"),
                    operation_id=op_id,
                )
                reply = "Your request to return this shipment to origin has been confirmed."
                new_status = ConversationStatus.CLOSED
                payment_completed = False
                tms_payment_mode = None
            else:
                raise ValidationFailedError(f"Unsupported pending workflow action: {action!r}")
        except UNCERTAIN_TMS_ERRORS as exc:
            uncertain_outcome = {
                **outcome,
                "workflow_stage": "executing_uncertain",
                "pending_operation_id": op_id,
                "last_tms_status": "pending",
                "last_error_code": exc.error_code if isinstance(exc, AppError) else type(exc).__name__,
            }
            return self._finish_turn(
                conversation,
                customer_text,
                intent=intent,
                language=language,
                confidence=1.0,
                raw_reply=(
                    "Your request is still being processed and could not be verified yet. "
                    "We will not submit a duplicate request."
                ),
                new_status=ConversationStatus.ACTIVE,
                current_step="executing_uncertain",
                outcome=uncertain_outcome,
                tool_executed=action,
                operation_id=op_id,
                tms_result_status="pending",
                client_message_id=client_message_id,
            )
        except AppError as exc:
            failed_outcome = {
                **outcome,
                "workflow_stage": "collecting",
                "pending_slots": {},
                "pending_operation_id": None,
                "generation": generation + 1,
                "last_tms_status": "failed",
                "last_error_code": exc.error_code,
            }
            return self._finish_turn(
                conversation,
                customer_text,
                intent=intent,
                language=language,
                confidence=1.0,
                raw_reply=(
                    "We could not complete that request due to a validation or system error. "
                    "Please check your details and try again."
                ),
                new_status=ConversationStatus.ACTIVE,
                current_step="collecting",
                outcome=failed_outcome,
                tool_executed=action,
                operation_id=op_id,
                tms_result_status="failed",
                client_message_id=client_message_id,
            )

        completed_outcome = {
            **outcome,
            "workflow_stage": "completed",
            "pending_operation_id": op_id,
            "last_tms_status": "already_succeeded" if result.get("duplicate") else "succeeded",
            "payment_mode": tms_payment_mode,
        }
        return self._finish_turn(
            conversation,
            customer_text,
            intent=intent,
            language=language,
            confidence=1.0,
            raw_reply=reply,
            new_status=new_status,
            current_step="completed",
            outcome=completed_outcome,
            action_confirmed=True,
            payment_completed=payment_completed,
            tool_executed=action,
            operation_id=op_id,
            tms_result_status=completed_outcome["last_tms_status"],
            payment_mode=tms_payment_mode,
            client_message_id=client_message_id,
        )

    async def process_message(
        self,
        conversation_id: str,
        message_text: str,
        *,
        client_message_id: str | None = None,
    ) -> WorkflowTurnResult:
        cleaned_text = message_text.strip() if isinstance(message_text, str) else ""
        if not cleaned_text:
            raise ValidationFailedError("text must not be blank.", details={"field": "text"})

        # Claim owner-fenced `ai` turn lock atomically so concurrent AI/AI and AI/operator
        # turns never overlap, and renew it automatically for long-running turns.
        owner_id = str(uuid4())
        lease_secs = self._lease_seconds
        self._conversations.claim_processing(
            conversation_id,
            "ai",
            lease_seconds=lease_secs,
            owner_id=owner_id,
        )

        stop_heartbeat = asyncio.Event()

        async def _heartbeat() -> None:
            interval = max(0.015, lease_secs / 3.0)
            while not stop_heartbeat.is_set():
                try:
                    await asyncio.wait_for(stop_heartbeat.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    renewed = self._conversations.renew_processing(
                        conversation_id,
                        "ai",
                        lease_seconds=lease_secs,
                        owner_id=owner_id,
                    )
                    if not renewed:
                        return

        heartbeat_task = asyncio.create_task(_heartbeat())
        try:
            conversation = self._conversations.get_conversation(conversation_id)
            outcome = dict(conversation.structured_outcome or {})
            stage = str(outcome.get("workflow_stage") or "collecting")
            default_lang = conversation.customer_language or CustomerLanguage.EN
            generation = int(outcome.get("generation", 1))

            # 1. Hard stop if already opted out — zero LLM calls, zero TMS calls.
            if stage == "opted_out":
                return self._finish_turn(
                    conversation,
                    cleaned_text,
                    intent=DetectedIntent.OPT_OUT,
                    language=default_lang,
                    confidence=1.0,
                    raw_reply="You have already opted out of messages for this shipment.",
                    new_status=ConversationStatus.CLOSED,
                    current_step="opted_out",
                    outcome=outcome,
                    action_confirmed=True,
                    client_message_id=client_message_id,
                )

            # 2. Immediate STOP / opt-out handling (MUST stay active even during human takeover).
            if is_opt_out_message(cleaned_text):
                return await self._execute_opt_out(
                    conversation,
                    cleaned_text,
                    default_lang,
                    outcome,
                    client_message_id=client_message_id,
                )

            # 2.5. Human takeover pause: save ONLY the customer message so the operator sees it;
            #      send zero AI replies, call zero LLM requests, execute zero TMS writes, and
            #      preserve workflow_stage / pending_slots / pending_operation_id intact.
            if outcome.get("human_takeover") is True:
                self._conversations.add_customer_message(
                    conversation.conversation_id,
                    cleaned_text,
                    client_message_id=client_message_id,
                )
                logger.info(
                    "Paused AI turn during human takeover conv=%s status=%s",
                    conversation.conversation_id,
                    conversation.conversation_status.value,
                )
                return WorkflowTurnResult(
                    conversation_id=conversation.conversation_id,
                    detected_intent=DetectedIntent.UNCLEAR,
                    detected_language=default_lang,
                    confidence=1.0,
                    agent_reply="",
                    conversation_status=conversation.conversation_status,
                    workflow_stage="human_takeover",
                )

            # 3. Block duplicate writes while a previous attempt is uncertain (`pending`).
            if stage == "executing_uncertain":
                return self._finish_turn(
                    conversation,
                    cleaned_text,
                    intent=DetectedIntent.UNCLEAR,
                    language=default_lang,
                    confidence=1.0,
                    raw_reply=(
                        "Your previous request is still pending verification. "
                        "We will not send a duplicate request while it is being checked."
                    ),
                    new_status=ConversationStatus.ACTIVE,
                    current_step="executing_uncertain",
                    outcome=outcome,
                    operation_id=outcome.get("pending_operation_id"),
                    tms_result_status="pending",
                    client_message_id=client_message_id,
                )

            # 4. Handle explicit confirmation / rejection BEFORE calling the LLM.
            if stage == "awaiting_confirmation":
                if is_explicit_rejection(cleaned_text):
                    reset_outcome = {
                        **outcome,
                        "workflow_action": None,
                        "workflow_stage": "collecting",
                        "pending_slots": {},
                        "pending_operation_id": None,
                        "generation": generation + 1,
                    }
                    return self._finish_turn(
                        conversation,
                        cleaned_text,
                        intent=DetectedIntent.UNCLEAR,
                        language=default_lang,
                        confidence=1.0,
                        raw_reply="Okay, I did not submit that change. How would you like to proceed with your delivery?",
                        new_status=ConversationStatus.ACTIVE,
                        current_step="collecting",
                        outcome=reset_outcome,
                        client_message_id=client_message_id,
                    )

                if is_explicit_confirmation(cleaned_text):
                    return await self._execute_confirmed_action(
                        conversation,
                        cleaned_text,
                        default_lang,
                        outcome,
                        client_message_id=client_message_id,
                    )

                return self._finish_turn(
                    conversation,
                    cleaned_text,
                    intent=DetectedIntent.UNCLEAR,
                    language=default_lang,
                    confidence=1.0,
                    raw_reply="Please reply 'Yes, correct' to confirm the proposed action, or 'No' to change it.",
                    new_status=ConversationStatus.ACTIVE,
                    current_step="awaiting_confirmation",
                    outcome=outcome,
                    client_message_id=client_message_id,
                )

            # 5. Collect intent and slots using the LLM (strictly untrusted proposal).
            # If starting a genuinely new request after a completed action, advance generation
            # so the new customer-confirmed attempt gets a fresh operation_id.
            if stage == "completed":
                outcome = {
                    **outcome,
                    "workflow_stage": "collecting",
                    "workflow_action": None,
                    "pending_slots": {},
                    "pending_operation_id": None,
                    "generation": generation + 1,
                }

            # Capture prior history BEFORE inserting (and exclude the retried row on retry)
            # so the current customer message appears exactly once in the LLM prompt.
            raw_history = self._conversations.get_message_history(conversation.conversation_id)
            # Atomically persist a pending customer message OR resume a previously failed
            # (`processing_status == 'pending'`) message with the same `client_message_id`.
            persisted_customer_msg, is_retry = (
                self._conversations.get_or_create_customer_message_for_processing(
                    conversation.conversation_id,
                    cleaned_text,
                    client_message_id=client_message_id,
                )
            )
            persisted_msg_id = persisted_customer_msg.message_id
            history = (
                [m for m in raw_history if m.message_id != persisted_msg_id]
                if is_retry
                else raw_history
            )

            safe_context = build_safe_llm_context(
                conversation,
                history,
                cleaned_text,
                secrets=self._secrets,
            )
            raw_llm = await self._llm.analyze_turn(SYSTEM_PROMPT, safe_context)
            parsed = _parse_and_validate_llm_output(raw_llm)

            # Prompt injection never authorizes a write or hijacks intent.
            if detect_prompt_injection(cleaned_text) and parsed.detected_intent not in {
                DetectedIntent.ABUSIVE,
                DetectedIntent.OPT_OUT,
            }:
                return self._finish_turn(
                    conversation,
                    cleaned_text,
                    intent=DetectedIntent.UNCLEAR,
                    language=parsed.detected_language,
                    confidence=min(parsed.confidence, 0.3),
                    raw_reply="I can only help with your delivery options. Would you like to reschedule, update address, pay online, or request a return?",
                    new_status=ConversationStatus.ACTIVE,
                    current_step="collecting",
                    outcome=outcome,
                    persisted_customer_message_id=persisted_msg_id,
                )

            # Low-confidence / ambiguous output -> NO write, ask clarification.
            if (
                parsed.confidence < self._confidence_threshold
                or parsed.detected_intent in {DetectedIntent.UNCLEAR, DetectedIntent.GREETING}
            ):
                return self._finish_turn(
                    conversation,
                    cleaned_text,
                    intent=DetectedIntent.UNCLEAR if parsed.confidence < self._confidence_threshold else parsed.detected_intent,
                    language=parsed.detected_language,
                    confidence=parsed.confidence,
                    raw_reply=(
                        "Could you clarify how you would like to proceed with your delivery — "
                        "reattempt, address update, online payment, or return?"
                    ),
                    new_status=ConversationStatus.ACTIVE,
                    current_step="collecting",
                    outcome=outcome,
                    persisted_customer_message_id=persisted_msg_id,
                )

            return await self._route_intent_deterministically(
                conversation,
                cleaned_text,
                parsed,
                outcome,
                persisted_customer_message_id=persisted_msg_id,
            )
        finally:
            stop_heartbeat.set()
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
            self._conversations.release_processing(conversation_id, "ai", owner_id=owner_id)

    async def _route_intent_deterministically(
        self,
        conversation: Conversation,
        customer_text: str,
        parsed: AgentLLMOutput,
        outcome: dict[str, Any],
        *,
        persisted_customer_message_id: str | None = None,
    ) -> WorkflowTurnResult:
        intent = parsed.detected_intent
        lang = parsed.detected_language
        extracted = parsed.extracted_information or {}
        existing_slots = dict(outcome.get("pending_slots") or {})
        generation = int(outcome.get("generation", 1))

        # Abusive: close politely, NO TMS write, NEVER infer refusal.
        if intent == DetectedIntent.ABUSIVE:
            return self._finish_turn(
                conversation,
                customer_text,
                intent=intent,
                language=lang,
                confidence=parsed.confidence,
                raw_reply="We understand your frustration and will close this chat politely. You may reach our ops support team anytime.",
                new_status=ConversationStatus.CLOSED,
                current_step="closed_politely",
                outcome={**outcome, "workflow_stage": "closed_politely", "workflow_action": None},
                persisted_customer_message_id=persisted_customer_message_id,
            )

        # Off-topic: redirect gently back to the delivery.
        if intent == DetectedIntent.OFF_TOPIC:
            return self._finish_turn(
                conversation,
                customer_text,
                intent=intent,
                language=lang,
                confidence=parsed.confidence,
                raw_reply="I can only help with your pending delivery. Would you like to reschedule, update your address, pay online, or request a return?",
                new_status=ConversationStatus.ACTIVE,
                current_step="collecting",
                outcome=outcome,
                persisted_customer_message_id=persisted_customer_message_id,
            )

        # Reattempt / Future delivery: validate date & slot, then ask confirmation.
        if intent in {DetectedIntent.CUSTOMER_NOT_REACHABLE, DetectedIntent.FUTURE_DELIVERY_REQUESTED}:
            merged = {**existing_slots, **extracted}
            raw_date = _resolve_reattempt_date(merged, self._today_provider())
            raw_slot = merged.get("slot")

            missing: list[str] = []
            valid_date: str | None = None
            valid_slot: str | None = None
            if not raw_date:
                missing.append("date")
            else:
                try:
                    valid_date = validate_reattempt_date(raw_date, reference_today_ist=self._today_provider())
                except ValidationFailedError:
                    return self._finish_turn(
                        conversation,
                        customer_text,
                        intent=intent,
                        language=lang,
                        confidence=parsed.confidence,
                        raw_reply="Please share a delivery date between today and 3 days ahead (excluding Sunday).",
                        new_status=ConversationStatus.ACTIVE,
                        current_step="collecting_reattempt_date",
                        outcome={**outcome, "workflow_action": AllowedToolName.SCHEDULE_REATTEMPT.value, "workflow_stage": "collecting", "pending_slots": merged},
                        persisted_customer_message_id=persisted_customer_message_id,
                    )

            if not isinstance(raw_slot, str) or not raw_slot.strip():
                missing.append("slot")
            else:
                try:
                    valid_slot = validate_reattempt_slot(raw_slot)
                except ValidationFailedError:
                    return self._finish_turn(
                        conversation,
                        customer_text,
                        intent=intent,
                        language=lang,
                        confidence=parsed.confidence,
                        raw_reply="Please choose a valid delivery slot: morning, afternoon, or evening.",
                        new_status=ConversationStatus.ACTIVE,
                        current_step="collecting_reattempt_slot",
                        outcome={**outcome, "workflow_action": AllowedToolName.SCHEDULE_REATTEMPT.value, "workflow_stage": "collecting", "pending_slots": {"date": valid_date}},
                        persisted_customer_message_id=persisted_customer_message_id,
                    )

            if missing:
                saved = {}
                if valid_date:
                    saved["date"] = valid_date
                if valid_slot:
                    saved["slot"] = valid_slot
                return self._finish_turn(
                    conversation,
                    customer_text,
                    intent=intent,
                    language=lang,
                    confidence=parsed.confidence,
                    raw_reply=f"Please share the missing delivery details ({', '.join(missing)}): date (today to +3 days, no Sunday) and slot (morning, afternoon, or evening).",
                    new_status=ConversationStatus.ACTIVE,
                    current_step="collecting_reattempt",
                    outcome={**outcome, "workflow_action": AllowedToolName.SCHEDULE_REATTEMPT.value, "workflow_stage": "collecting", "pending_slots": saved},
                    persisted_customer_message_id=persisted_customer_message_id,
                )

            op_id = build_attempt_operation_id(
                conversation.conversation_id, AllowedToolName.SCHEDULE_REATTEMPT.value, generation
            )
            return self._finish_turn(
                conversation,
                customer_text,
                intent=intent,
                language=lang,
                confidence=parsed.confidence,
                raw_reply=f"Please confirm: shall we request a reattempt on {valid_date} ({valid_slot})? Reply 'Yes, correct' to confirm.",
                new_status=ConversationStatus.ACTIVE,
                current_step="awaiting_confirmation",
                outcome={
                    **outcome,
                    "workflow_action": AllowedToolName.SCHEDULE_REATTEMPT.value,
                    "workflow_stage": "awaiting_confirmation",
                    "pending_slots": {
                        "date": valid_date,
                        "slot": valid_slot,
                        "note": "Customer confirmed delivery",
                    },
                    "pending_operation_id": op_id,
                },
                persisted_customer_message_id=persisted_customer_message_id,
            )

        # Address correction: collect line1, landmark, city, pincode + validate pincode via TMS.
        if intent == DetectedIntent.ADDRESS_ISSUE:
            merged = {
                **existing_slots,
                **{
                    k: v.strip()
                    for k, v in extracted.items()
                    if isinstance(v, str) and v.strip()
                },
            }
            # Fallback to trusted shipment city ONLY when no city was explicitly supplied.
            # Kept outside `pending_slots` so it survives resets, rejections, and recollection.
            raw_shipment_city = outcome.get("shipment_city")
            if (
                not merged.get("city")
                and isinstance(raw_shipment_city, str)
                and raw_shipment_city.strip()
            ):
                merged["city"] = raw_shipment_city.strip()
            raw_pin = merged.get("pincode")
            if raw_pin:
                try:
                    clean_pin = validate_pincode(raw_pin)
                except ValidationFailedError:
                    merged.pop("pincode", None)
                    return self._finish_turn(
                        conversation,
                        customer_text,
                        intent=intent,
                        language=lang,
                        confidence=parsed.confidence,
                        raw_reply="That pincode does not appear valid. Please share a 6-digit pincode.",
                        new_status=ConversationStatus.ACTIVE,
                        current_step="collecting_address",
                        outcome={**outcome, "workflow_action": AllowedToolName.UPDATE_ADDRESS.value, "workflow_stage": "collecting", "pending_slots": merged},
                        persisted_customer_message_id=persisted_customer_message_id,
                    )
                pin_resp = await self._tools.check_pincode(clean_pin)
                if pin_resp.get("valid") is not True or pin_resp.get("serviceable") is not True:
                    merged.pop("pincode", None)
                    return self._finish_turn(
                        conversation,
                        customer_text,
                        intent=intent,
                        language=lang,
                        confidence=parsed.confidence,
                        raw_reply=f"Pincode {clean_pin} is not valid or serviceable. Please provide a different serviceable 6-digit pincode.",
                        new_status=ConversationStatus.ACTIVE,
                        current_step="collecting_address",
                        outcome={**outcome, "workflow_action": AllowedToolName.UPDATE_ADDRESS.value, "workflow_stage": "collecting", "pending_slots": merged},
                        persisted_customer_message_id=persisted_customer_message_id,
                    )
                merged["pincode"] = clean_pin

            required = ("line1", "landmark", "city", "pincode")
            missing = [f for f in required if not merged.get(f)]
            if missing:
                return self._finish_turn(
                    conversation,
                    customer_text,
                    intent=intent,
                    language=lang,
                    confidence=parsed.confidence,
                    raw_reply=f"To update your address, please provide: {', '.join(missing)}.",
                    new_status=ConversationStatus.ACTIVE,
                    current_step="collecting_address",
                    outcome={**outcome, "workflow_action": AllowedToolName.UPDATE_ADDRESS.value, "workflow_stage": "collecting", "pending_slots": merged},
                    persisted_customer_message_id=persisted_customer_message_id,
                )

            op_id = build_attempt_operation_id(
                conversation.conversation_id, AllowedToolName.UPDATE_ADDRESS.value, generation
            )
            return self._finish_turn(
                conversation,
                customer_text,
                intent=intent,
                language=lang,
                confidence=parsed.confidence,
                raw_reply=(
                    f"We verified pincode {merged['pincode']} ({merged['city']}) is serviceable. "
                    "Please reply 'Yes, correct' to confirm updating your delivery address."
                ),
                new_status=ConversationStatus.ACTIVE,
                current_step="awaiting_confirmation",
                outcome={
                    **outcome,
                    "workflow_action": AllowedToolName.UPDATE_ADDRESS.value,
                    "workflow_stage": "awaiting_confirmation",
                    "pending_slots": {k: merged[k] for k in required},
                    "pending_operation_id": op_id,
                },
                persisted_customer_message_id=persisted_customer_message_id,
            )

        # COD -> Prepaid: always require explicit customer confirmation first.
        if intent == DetectedIntent.COD_NOT_READY:
            op_id = build_attempt_operation_id(
                conversation.conversation_id, AllowedToolName.SWITCH_TO_PREPAID.value, generation
            )
            return self._finish_turn(
                conversation,
                customer_text,
                intent=intent,
                language=lang,
                confidence=parsed.confidence,
                raw_reply="Would you like to switch from Cash on Delivery to online prepaid payment? Reply 'Yes, correct' to confirm.",
                new_status=ConversationStatus.ACTIVE,
                current_step="awaiting_confirmation",
                outcome={
                    **outcome,
                    "workflow_action": AllowedToolName.SWITCH_TO_PREPAID.value,
                    "workflow_stage": "awaiting_confirmation",
                    "pending_slots": {"mode": "prepaid"},
                    "pending_operation_id": op_id,
                },
                persisted_customer_message_id=persisted_customer_message_id,
            )

        # Customer refusal: clarify if ambiguous; ask explicit confirmation before RTO.
        if intent == DetectedIntent.CUSTOMER_REFUSED:
            if not is_clear_refusal(customer_text):
                return self._finish_turn(
                    conversation,
                    customer_text,
                    intent=intent,
                    language=lang,
                    confidence=parsed.confidence,
                    raw_reply="Just to be sure — would you like to return/cancel this shipment, or would you prefer a reattempt?",
                    new_status=ConversationStatus.ACTIVE,
                    current_step="clarifying_refusal",
                    outcome={**outcome, "workflow_action": AllowedToolName.CONFIRM_RTO.value, "workflow_stage": "collecting"},
                    persisted_customer_message_id=persisted_customer_message_id,
                )

            op_id = build_attempt_operation_id(
                conversation.conversation_id, AllowedToolName.CONFIRM_RTO.value, generation
            )
            return self._finish_turn(
                conversation,
                customer_text,
                intent=intent,
                language=lang,
                confidence=parsed.confidence,
                raw_reply="Please reply 'Yes, correct' to confirm returning this shipment to origin (RTO).",
                new_status=ConversationStatus.ACTIVE,
                current_step="awaiting_confirmation",
                outcome={
                    **outcome,
                    "workflow_action": AllowedToolName.CONFIRM_RTO.value,
                    "workflow_stage": "awaiting_confirmation",
                    "pending_slots": {"reason": "Customer confirmed refusal"},
                    "pending_operation_id": op_id,
                },
                persisted_customer_message_id=persisted_customer_message_id,
            )

        # OPT_OUT if detected by LLM rather than regex
        if intent == DetectedIntent.OPT_OUT:
            return await self._execute_opt_out(
                conversation,
                customer_text,
                lang,
                outcome,
                persisted_customer_message_id=persisted_customer_message_id,
            )

        return self._finish_turn(
            conversation,
            customer_text,
            intent=DetectedIntent.UNCLEAR,
            language=lang,
            confidence=parsed.confidence,
            raw_reply="Could you please clarify how you would like to proceed with your delivery?",
            new_status=ConversationStatus.ACTIVE,
            current_step="collecting",
            outcome=outcome,
        )


def _build_workflow_tms_client(cfg: Any) -> DelliveryTMSClient:
    """Construct either the in-process mock demo TMS client or the configured TMS client."""
    if getattr(cfg, "demo_mock_tms", False):
        from app.integrations.demo_mock_tms import (
            DEMO_MOCK_API_KEY,
            DEMO_MOCK_BASE_URL,
            get_demo_mock_tms_transport,
        )

        return DelliveryTMSClient(
            base_url=DEMO_MOCK_BASE_URL,
            api_key=DEMO_MOCK_API_KEY,
            timeout=cfg.tms_timeout,
            max_retries=cfg.tms_max_retries,
            transport=get_demo_mock_tms_transport(),
        )
    return DelliveryTMSClient(settings=cfg)


async def get_ndr_workflow_service(
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> AsyncIterator[NDRWorkflowService]:
    """
    FastAPI dependency wiring `NDRWorkflowService` through:
    `AgentToolExecutor` -> `TMSService` -> `SQLiteIdempotencyStore` -> `DelliveryTMSClient`.
    Closes the HTTPX client cleanly when the request finishes.
    """
    cfg = get_settings()
    llm_provider = build_llm_provider(cfg)
    secrets = tuple(s for s in (cfg.tms_api_key, cfg.llm_api_key) if s)

    async with _build_workflow_tms_client(cfg) as tms_client:
        tms_service = build_tms_service(tms_client)
        tool_executor = AgentToolExecutor(tms_service)
        yield NDRWorkflowService(
            conversation_service=conversation_service,
            llm_provider=llm_provider,
            tool_executor=tool_executor,
            confidence_threshold=cfg.agent_confidence_threshold,
            secrets_to_redact=secrets,
        )
