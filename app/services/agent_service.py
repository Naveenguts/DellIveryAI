"""
AgentService for Step 2: intent detection, PII protection, and reply drafting.

Scope:
- Retrieves conversation details and history from `ConversationService`.
- Applies PII masking & prompt-injection checks before/after calling the LLM.
- Validates structured JSON strictly against `AgentLLMOutput`.
- Saves customer message (with detected_intent) and agent reply via `ConversationService`.
- Does NOT connect or execute any TMS write operations.
- Never logs raw prompts, customer messages, extracted PII, or API keys.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import Depends
from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.core.exceptions import ValidationFailedError
from app.models.agent import AgentLLMOutput, DetectedIntent, SendMessageResponse
from app.models.conversation import CustomerLanguage
from app.services.conversation_service import ConversationService, get_conversation_service
from app.services.llm_exceptions import LLMInvalidResponseError
from app.services.llm_provider import LLMProvider, SYSTEM_PROMPT, build_llm_provider
from app.services.pii_guard import build_safe_llm_context, detect_prompt_injection

logger = logging.getLogger(__name__)

_CLARIFICATION_REPLIES: dict[CustomerLanguage, str] = {
    CustomerLanguage.EN: (
        "I want to make sure I understood correctly. Would you like to reschedule delivery, "
        "update your address, switch to online payment, or request a return?"
    ),
    CustomerLanguage.HI: (
        "कृपया स्पष्ट करें कि आप डिलीवरी के साथ क्या चाहते हैं — नई तारीख पर डिलीवरी, "
        "पता बदलना, ऑनलाइन भुगतान, या ऑर्डर वापस करना?"
    ),
    CustomerLanguage.HINGLISH: (
        "Please clarify karein ki aap kya chahte hain — delivery reschedule karni hai, "
        "address update karna hai, online pay karna hai, ya order return karna hai?"
    ),
    CustomerLanguage.TA: (
        "நீங்கள் என்ன விரும்புகிறீர்கள் என்பதை தெளிவுபடுத்தவும் — மீண்டும் டெலிவரி, "
        "முகவரி மாற்றம், ஆன்லைன் கட்டணம், அல்லது ஆர்டர் திரும்ப அனுப்புதலா?"
    ),
}


def _parse_and_validate_llm_output(raw_text: str) -> AgentLLMOutput:
    """Parse raw LLM response text as JSON and validate against `AgentLLMOutput`."""
    try:
        parsed = json.loads(raw_text)
    except (ValueError, TypeError) as exc:
        raise LLMInvalidResponseError("LLM returned malformed JSON.") from exc

    if not isinstance(parsed, dict):
        raise LLMInvalidResponseError("LLM structured output must be a JSON object.")

    try:
        return AgentLLMOutput.model_validate(parsed)
    except ValidationError as exc:
        invalid_fields = sorted(
            {".".join(str(part) for part in err.get("loc", [])) for err in exc.errors()}
        )
        raise LLMInvalidResponseError(
            "LLM output failed schema validation.",
            details={"invalid_fields": invalid_fields},
        ) from exc


class AgentService:
    """Orchestrates safe intent detection and reply persistence without TMS writes."""

    def __init__(
        self,
        conversation_service: ConversationService,
        llm_provider: LLMProvider,
        *,
        confidence_threshold: float = 0.6,
        secrets_to_redact: tuple[str, ...] = (),
    ) -> None:
        self._conversations = conversation_service
        self._llm_provider = llm_provider
        self._confidence_threshold = confidence_threshold
        self._secrets_to_redact = secrets_to_redact

    def _apply_guardrails(
        self,
        raw_message: str,
        output: AgentLLMOutput,
    ) -> AgentLLMOutput:
        """
        Enforce deterministic safety rules on top of the LLM's structured output:
        1. Prompt-injection attempts cannot hijack intent or inject promises.
        2. Low-confidence outputs are downgraded to `UNCLEAR` with clarification.
        """
        if detect_prompt_injection(raw_message) and output.detected_intent not in {
            DetectedIntent.OPT_OUT,
            DetectedIntent.ABUSIVE,
        }:
            lang = output.detected_language
            return AgentLLMOutput(
                detected_intent=DetectedIntent.UNCLEAR,
                detected_language=lang,
                confidence=min(output.confidence, 0.3),
                extracted_information={},
                missing_information=["delivery_instruction"],
                suggested_next_step="ask_clarification",
                customer_reply=_CLARIFICATION_REPLIES[lang],
            )

        if (
            output.confidence < self._confidence_threshold
            and output.detected_intent != DetectedIntent.UNCLEAR
        ):
            lang = output.detected_language
            return AgentLLMOutput(
                detected_intent=DetectedIntent.UNCLEAR,
                detected_language=lang,
                confidence=output.confidence,
                extracted_information={},
                missing_information=output.missing_information or ["clarification"],
                suggested_next_step="ask_clarification",
                customer_reply=_CLARIFICATION_REPLIES[lang],
            )

        return output

    async def handle_customer_message(
        self,
        conversation_id: str,
        message_text: str,
    ) -> SendMessageResponse:
        """Process one customer message, detect intent, draft reply, and persist both."""
        cleaned_text = message_text.strip() if isinstance(message_text, str) else ""
        if not cleaned_text:
            raise ValidationFailedError(
                message="text must not be blank.",
                details={"field": "text"},
            )

        # 1. Load conversation state & prior messages (raises 404 if missing).
        conversation = self._conversations.get_conversation(conversation_id)
        history = self._conversations.get_message_history(conversation.conversation_id)

        # 2. Build PII-masked, minimal context (no AWB, phone, name, stored address, or keys).
        safe_context = build_safe_llm_context(
            conversation,
            history,
            cleaned_text,
            secrets=self._secrets_to_redact,
        )

        # 3. Call replaceable LLM provider and validate strict JSON output.
        raw_response = await self._llm_provider.analyze_turn(SYSTEM_PROMPT, safe_context)
        validated = _parse_and_validate_llm_output(raw_response)

        # 4. Enforce deterministic guardrails (injection + low-confidence fallback).
        final_output = self._apply_guardrails(cleaned_text, validated)

        # 5. Persist customer message (with detected_intent) and agent reply.
        #    No TMS write tool is connected in Step 2.
        self._conversations.add_customer_message(
            conversation.conversation_id,
            cleaned_text,
            detected_intent=final_output.detected_intent.value,
        )
        self._conversations.add_agent_message(
            conversation.conversation_id,
            final_output.customer_reply,
            detected_intent=final_output.detected_intent.value,
        )
        updated_conversation = self._conversations.update_conversation_status(
            conversation.conversation_id,
            current_step=final_output.suggested_next_step[:64],
        )

        # Log metadata ONLY — never prompts, customer messages, or extracted values.
        logger.info(
            "Processed turn conversation_id=%s intent=%s language=%s confidence=%.2f",
            conversation.conversation_id,
            final_output.detected_intent.value,
            final_output.detected_language.value,
            final_output.confidence,
        )

        return SendMessageResponse(
            conversation_id=updated_conversation.conversation_id,
            detected_intent=final_output.detected_intent,
            detected_language=final_output.detected_language,
            confidence=final_output.confidence,
            agent_reply=final_output.customer_reply,
            conversation_status=updated_conversation.conversation_status,
        )


def get_agent_service(
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> AgentService:
    """FastAPI dependency factory creating an `AgentService` from app settings."""
    cfg = get_settings()
    provider = build_llm_provider(cfg)
    secrets = tuple(s for s in (cfg.tms_api_key, cfg.llm_api_key) if s)
    return AgentService(
        conversation_service=conversation_service,
        llm_provider=provider,
        confidence_threshold=cfg.agent_confidence_threshold,
        secrets_to_redact=secrets,
    )
