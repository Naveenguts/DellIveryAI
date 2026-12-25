"""
Service layer for the official Challenge Evaluation API (`/api/eval/*`).

Reuses existing project components without duplicating business logic:
- `DelliveryTMSClient` (with explicit per-session `api_key` — never global fallback)
- `TMSService` & `SQLiteIdempotencyStore` (existing retries, rate limits, deadlines, fencing)
- `AgentToolExecutor` (exact 5 approved write tools)
- `NDRWorkflowService` (deterministic state machine, safety checks, opt-out)
- `ConversationService` & `SQLiteConversationStore` (persistent state & history)
- `EvalSessionKeyStore` (in-memory only key isolation; raw keys never hit disk or logs)
"""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import Any

from fastapi import status

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError, NotFoundError
from app.integrations.tms_client import DelliveryTMSClient
from app.integrations.tms_exceptions import (
    TMSAuthenticationError,
    TMSInvalidResponseError,
)
from app.models.conversation import CustomerLanguage
from app.models.eval import (
    EvalMessageItem,
    EvalSendMessageResponse,
    EvalStartConversationResponse,
)
from app.models.ndr import NDRReasonCode
from app.services.agent_tools import AgentToolExecutor
from app.services.conversation_service import ConversationService, _validate_awb
from app.services.eval_session_store import EvalSessionKeyStore
from app.services.llm_provider import LLMProvider, build_llm_provider
from app.services.ndr_workflow import NDRWorkflowService
from app.services.response_safety import enforce_response_safety
from app.services.tms_service import TMSService, build_tms_service

logger = logging.getLogger(__name__)

# Safe, promise-free initial outbound prompts indexed by language and NDR reason.
_REASON_LABELS: dict[NDRReasonCode, dict[CustomerLanguage, str]] = {
    NDRReasonCode.CUSTOMER_NOT_REACHABLE: {
        CustomerLanguage.EN: "we could not reach you for delivery",
        CustomerLanguage.HI: "डिलीवरी के समय आपसे संपर्क नहीं हो सका",
        CustomerLanguage.HINGLISH: "delivery ke time aapse contact nahi ho paya",
        CustomerLanguage.TA: "டெலிவரிக்கு உங்களைத் தொடர்பு கொள்ள முடியவில்லை",
    },
    NDRReasonCode.ADDRESS_ISSUE: {
        CustomerLanguage.EN: "there was an issue finding your delivery address",
        CustomerLanguage.HI: "डिलीवरी पता खोजने में समस्या आई",
        CustomerLanguage.HINGLISH: "delivery address milne mein problem hui",
        CustomerLanguage.TA: "உங்கள் டெலிவரி முகவரியைக் கண்டுபிடிப்பதில் சிக்கல் இருந்தது",
    },
    NDRReasonCode.COD_NOT_READY: {
        CustomerLanguage.EN: "Cash on Delivery payment was not ready",
        CustomerLanguage.HI: "कैश ऑन डिलीवरी भुगतान तैयार नहीं था",
        CustomerLanguage.HINGLISH: "Cash on Delivery payment ready nahi tha",
        CustomerLanguage.TA: "கேஷ் ஆன் டெலிவரி கட்டணம் தயாராக இல்லை",
    },
    NDRReasonCode.CUSTOMER_REFUSED: {
        CustomerLanguage.EN: "the delivery was marked as refused",
        CustomerLanguage.HI: "डिलीवरी लेने से मना किया गया था",
        CustomerLanguage.HINGLISH: "delivery refuse mark hui thi",
        CustomerLanguage.TA: "டெலிவரி மறுக்கப்பட்டதாக குறிக்கப்பட்டுள்ளது",
    },
    NDRReasonCode.FUTURE_DELIVERY_REQUESTED: {
        CustomerLanguage.EN: "you requested delivery on another date",
        CustomerLanguage.HI: "आपने किसी अन्य तारीख पर डिलीवरी का अनुरोध किया था",
        CustomerLanguage.HINGLISH: "aapne kisi aur date pe delivery request ki thi",
        CustomerLanguage.TA: "மற்றொரு தேதியில் டெலிவரி கேட்டிருந்தீர்கள்",
    },
}

_INITIAL_TEMPLATES: dict[CustomerLanguage, str] = {
    CustomerLanguage.EN: (
        "Hi, we tried to deliver your shipment ({reason}). "
        "How would you like to proceed — reschedule delivery, update your address, "
        "switch to online prepaid payment, or return the order? Reply STOP to opt out."
    ),
    CustomerLanguage.HI: (
        "नमस्ते, हम आपका पार्सल डिलीवर करने की कोशिश कर रहे थे ({reason})। "
        "आप आगे क्या चाहते हैं — नई तारीख पर डिलीवरी, पता अपडेट, ऑनलाइन प्रीपेड भुगतान, "
        "या ऑर्डर रिटर्न? मैसेज बंद करने के लिए STOP लिखें।"
    ),
    CustomerLanguage.HINGLISH: (
        "Hi, hum aapka shipment deliver karne ki koshish kar rahe the ({reason}). "
        "Aap kaise proceed karna chahenge — delivery reschedule, address update, "
        "online prepaid payment, ya order return? Opt out ke liye STOP reply karein."
    ),
    CustomerLanguage.TA: (
        "வணக்கம், உங்கள் பார்சலை டெலிவரி செய்ய முயன்றோம் ({reason}). "
        "எப்படி தொடர விரும்புகிறீர்கள் — மீண்டும் டெலிவரி, முகவரி மாற்றம், ஆன்லைன் கட்டணம், "
        "அல்லது ஆர்டர் திரும்ப அனுப்புதல்? செய்திகளை நிறுத்த STOP எனப் பதிலளிக்கவும்."
    ),
}


def build_initial_outreach_message(
    reason_code: NDRReasonCode,
    language: CustomerLanguage,
) -> str:
    """Build a polite, PII-free, promise-free initial outbound message."""
    reason_text = _REASON_LABELS[reason_code][language]
    raw = _INITIAL_TEMPLATES[language].format(reason=reason_text)
    safe_reply, _ = enforce_response_safety(
        raw,
        language,
        action_confirmed=False,
        payment_completed=False,
    )
    return safe_reply


def _extract_ndr_record(awb: str, ndr_payload: dict[str, Any]) -> dict[str, Any]:
    """Extract the matching NDR entry from the documented `GET /v1/ndr?awb=` payload."""
    data = ndr_payload.get("data")
    if not isinstance(data, list) or not data:
        raise NotFoundError(
            message=f"No NDR record was found for AWB '{awb}'.",
            details={"awb": awb},
        )
    target = awb.upper()
    for item in data:
        if isinstance(item, dict) and str(item.get("awb") or "").strip().upper() == target:
            return item
    first = data[0]
    if isinstance(first, dict):
        return first
    raise TMSInvalidResponseError("TMS NDR response contained an invalid record format.")


def _extract_reason_code(ndr_record: dict[str, Any]) -> NDRReasonCode:
    raw_reason = ndr_record.get("reason_code")
    if not isinstance(raw_reason, str) or not raw_reason.strip():
        raise TMSInvalidResponseError("TMS NDR record is missing reason_code.")
    try:
        return NDRReasonCode(raw_reason.strip().upper())
    except ValueError as exc:
        raise TMSInvalidResponseError(
            "TMS NDR record contained an unsupported reason_code."
        ) from exc


def _extract_language(ndr_record: dict[str, Any]) -> CustomerLanguage:
    customer = ndr_record.get("customer")
    if not isinstance(customer, dict):
        return CustomerLanguage.EN
    raw_lang = customer.get("preferred_language")
    if not isinstance(raw_lang, str) or not raw_lang.strip():
        return CustomerLanguage.EN
    try:
        return CustomerLanguage(raw_lang.strip().lower())
    except ValueError:
        return CustomerLanguage.EN


def _extract_shipment_city(shipment: dict[str, Any]) -> str | None:
    """
    Extract ONLY the non-PII `city` field from `shipment["address"]["city"]`.
    Returns None if absent, null, non-string, or blank — never invents a value.
    """
    address = shipment.get("address")
    if not isinstance(address, dict):
        return None
    raw_city = address.get("city")
    if not isinstance(raw_city, str):
        return None
    cleaned = raw_city.strip()
    return cleaned or None


def _validate_shipment_eligibility(awb: str, shipment: dict[str, Any]) -> None:
    """Verify the shipment is eligible for NDR rescue outreach before messaging."""
    if not isinstance(shipment, dict):
        raise TMSInvalidResponseError("TMS shipment response was not a JSON object.")

    if shipment.get("opted_out") is True:
        raise AppError(
            message=f"Shipment '{awb}' has opted out of customer messaging.",
            error_code="SHIPMENT_OPTED_OUT",
            status_code=status.HTTP_409_CONFLICT,
            details={"awb": awb},
        )

    raw_status = shipment.get("status")
    if isinstance(raw_status, str) and raw_status.strip().upper() != "NDR":
        raise AppError(
            message=f"Shipment '{awb}' is not in NDR status and is ineligible for rescue outreach.",
            error_code="SHIPMENT_NOT_ELIGIBLE",
            status_code=status.HTTP_409_CONFLICT,
            details={"awb": awb, "status": raw_status.strip().upper()},
        )


def _default_tms_client_factory(cfg: Settings, api_key: str) -> DelliveryTMSClient:
    return DelliveryTMSClient(settings=cfg, api_key=api_key)


class EvalService:
    """Coordinates `/api/eval/*` sessions with strict per-session TMS API key isolation."""

    def __init__(
        self,
        *,
        conversation_service: ConversationService,
        session_keys: EvalSessionKeyStore,
        settings: Settings | None = None,
        llm_provider_factory: Callable[[Settings], LLMProvider] = build_llm_provider,
        tms_client_factory: Callable[[Settings, str], DelliveryTMSClient] = _default_tms_client_factory,
        tms_service_factory: Callable[[DelliveryTMSClient], TMSService] = build_tms_service,
    ) -> None:
        self._conversations = conversation_service
        self._session_keys = session_keys
        self._settings = settings or get_settings()
        self._llm_provider_factory = llm_provider_factory
        self._tms_client_factory = tms_client_factory
        self._tms_service_factory = tms_service_factory

    async def start_conversation(
        self,
        *,
        awb: str,
        tms_api_key: str,
    ) -> EvalStartConversationResponse:
        """
        Validate shipment/NDR state using the supplied `tms_api_key`, create a
        persistent conversation, bind the key strictly in memory, and return the
        initial outbound agent message.
        """
        clean_awb = _validate_awb(awb)
        clean_key = tms_api_key.strip() if isinstance(tms_api_key, str) else ""
        if not clean_key:
            raise TMSAuthenticationError("tms_api_key is required to start an evaluation session.")

        async with self._tms_client_factory(self._settings, clean_key) as tms_client:
            tms_service = self._tms_service_factory(tms_client)
            shipment = await tms_service.get_shipment(clean_awb)
            _validate_shipment_eligibility(clean_awb, shipment)
            ndr_payload = await tms_service.get_ndr_by_awb(clean_awb)

        ndr_record = _extract_ndr_record(clean_awb, ndr_payload)
        reason_code = _extract_reason_code(ndr_record)
        language = _extract_language(ndr_record)
        shipment_city = _extract_shipment_city(shipment)

        initial_outcome: dict[str, Any] = {
            "workflow_stage": "collecting",
            "generation": 1,
            "source": "eval",
        }
        if shipment_city is not None:
            initial_outcome["shipment_city"] = shipment_city

        conversation = self._conversations.create_conversation(
            awb=clean_awb,
            ndr_reason=reason_code,
            customer_language=language,
            current_step="initial_outreach",
            structured_outcome=initial_outcome,
        )
        self._session_keys.bind(conversation.conversation_id, clean_key)

        initial_message = build_initial_outreach_message(reason_code, language)
        try:
            self._conversations.add_agent_message(
                conversation.conversation_id,
                initial_message,
            )
        except Exception:
            self._session_keys.delete(conversation.conversation_id)
            raise

        logger.info(
            "Started eval conversation id=%s awb=%s reason=%s lang=%s key_fp=%s",
            conversation.conversation_id,
            clean_awb,
            reason_code.value,
            language.value,
            self._session_keys.fingerprint(conversation.conversation_id),
        )
        return EvalStartConversationResponse(
            conversation_id=conversation.conversation_id,
            messages=[EvalMessageItem(text=initial_message)],
        )

    async def send_message(
        self,
        *,
        conversation_id: str,
        text: str,
    ) -> EvalSendMessageResponse:
        """
        Process one customer message through `NDRWorkflowService` using ONLY the
        TMS API key bound to this evaluation conversation session.
        """
        conversation = self._conversations.get_conversation(conversation_id)
        session_api_key = self._session_keys.get(conversation.conversation_id)
        if not session_api_key:
            raise TMSAuthenticationError(
                message=(
                    "No active TMS API key is bound to this evaluation conversation "
                    "(it may have expired or the server restarted). Please start a new conversation."
                ),
                upstream_status=status.HTTP_401_UNAUTHORIZED,
            )

        llm_provider = self._llm_provider_factory(self._settings)
        secrets = tuple(s for s in (session_api_key, self._settings.llm_api_key) if s)

        async with self._tms_client_factory(self._settings, session_api_key) as tms_client:
            tms_service = self._tms_service_factory(tms_client)
            tool_executor = AgentToolExecutor(tms_service)
            workflow = NDRWorkflowService(
                conversation_service=self._conversations,
                llm_provider=llm_provider,
                tool_executor=tool_executor,
                confidence_threshold=self._settings.agent_confidence_threshold,
                secrets_to_redact=secrets,
            )
            turn = await workflow.process_message(conversation.conversation_id, text)

        logger.info(
            "Completed eval turn id=%s stage=%s status=%s tool=%s key_fp=%s",
            conversation.conversation_id,
            turn.workflow_stage,
            turn.conversation_status.value,
            turn.tool_executed,
            self._session_keys.fingerprint(conversation.conversation_id),
        )
        return EvalSendMessageResponse(messages=[EvalMessageItem(text=turn.agent_reply)])
