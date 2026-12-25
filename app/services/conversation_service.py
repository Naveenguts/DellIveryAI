"""
Business-facing service layer for conversation and message management.

Scope (Step 1 foundation):
- Manages conversation lifecycle state and message history persisted in SQLite.
- Contains NO LLM/agent logic and makes NO TMS API calls.
- Logs only safe identifiers and status metadata (never message text or PII).
"""

from __future__ import annotations

from functools import lru_cache
import logging
import re
from typing import Any
from uuid import uuid4

from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationFailedError
from app.models.agent import is_phone_like_client_id
from app.models.conversation import (
    Conversation,
    ConversationStatus,
    CustomerLanguage,
    Message,
    MessageSender,
)
from app.models.ndr import NDRReasonCode
from app.services.conversation_store import SQLiteConversationStore, get_conversation_store

logger = logging.getLogger(__name__)

_SAFE_ID_PATTERN = re.compile(r"^[A-Za-z0-9:_-]{1,128}$")
_SAFE_AWB_PATTERN = re.compile(r"^[A-Za-z0-9_-]{3,64}$")
_MAX_MESSAGE_LENGTH = 4000
_MAX_STEP_LENGTH = 64
_MAX_INTENT_LENGTH = 128


def _validate_id(value: str, field_name: str) -> str:
    cleaned = value.strip() if isinstance(value, str) else ""
    if not _SAFE_ID_PATTERN.match(cleaned):
        raise ValidationFailedError(
            message=f"{field_name} must be 1-128 characters using letters, digits, ':', '_', or '-'.",
            details={"field": field_name},
        )
    return cleaned


def _validate_awb(awb: str) -> str:
    cleaned = awb.strip().upper() if isinstance(awb, str) else ""
    if not _SAFE_AWB_PATTERN.match(cleaned):
        raise ValidationFailedError(
            message="awb must be 3-64 characters using letters, digits, '_', or '-'.",
            details={"field": "awb"},
        )
    return cleaned


def _validate_reason(reason: NDRReasonCode | str) -> NDRReasonCode:
    if isinstance(reason, NDRReasonCode):
        return reason
    try:
        return NDRReasonCode(reason.strip().upper())
    except (AttributeError, ValueError) as exc:
        allowed = [code.value for code in NDRReasonCode]
        raise ValidationFailedError(
            message=f"Unsupported ndr_reason. Expected one of: {allowed}.",
            details={"field": "ndr_reason", "allowed_values": allowed},
        ) from exc


def _validate_language(language: CustomerLanguage | str | None) -> CustomerLanguage | None:
    if language is None:
        return None
    if isinstance(language, CustomerLanguage):
        return language
    try:
        return CustomerLanguage(language.strip().lower())
    except (AttributeError, ValueError) as exc:
        allowed = [lang.value for lang in CustomerLanguage]
        raise ValidationFailedError(
            message=f"Unsupported customer_language. Expected one of: {allowed}.",
            details={"field": "customer_language", "allowed_values": allowed},
        ) from exc


def _validate_status(value: ConversationStatus | str) -> ConversationStatus:
    if isinstance(value, ConversationStatus):
        return value
    try:
        return ConversationStatus(value.strip().lower())
    except (AttributeError, ValueError) as exc:
        allowed = [st.value for st in ConversationStatus]
        raise ValidationFailedError(
            message=f"Unsupported conversation_status. Expected one of: {allowed}.",
            details={"field": "conversation_status", "allowed_values": allowed},
        ) from exc


def _validate_message_text(text: str) -> str:
    cleaned = text.strip() if isinstance(text, str) else ""
    if not cleaned:
        raise ValidationFailedError(
            message="message_text must not be blank.",
            details={"field": "message_text"},
        )
    if len(cleaned) > _MAX_MESSAGE_LENGTH:
        raise ValidationFailedError(
            message=f"message_text must be at most {_MAX_MESSAGE_LENGTH} characters.",
            details={"field": "message_text"},
        )
    return cleaned


def _validate_optional_intent(intent: str | None) -> str | None:
    if intent is None:
        return None
    cleaned = intent.strip()
    if not cleaned:
        raise ValidationFailedError(
            message="detected_intent must not be blank when provided.",
            details={"field": "detected_intent"},
        )
    if len(cleaned) > _MAX_INTENT_LENGTH:
        raise ValidationFailedError(
            message=f"detected_intent must be at most {_MAX_INTENT_LENGTH} characters.",
            details={"field": "detected_intent"},
        )
    return cleaned


def _validate_step(step: str) -> str:
    cleaned = step.strip() if isinstance(step, str) else ""
    if not cleaned:
        raise ValidationFailedError(
            message="current_step must not be blank.",
            details={"field": "current_step"},
        )
    if len(cleaned) > _MAX_STEP_LENGTH:
        raise ValidationFailedError(
            message=f"current_step must be at most {_MAX_STEP_LENGTH} characters.",
            details={"field": "current_step"},
        )
    return cleaned


class ConversationService:
    """Service layer managing persisted NDR rescue conversations and messages."""

    def __init__(self, store: SQLiteConversationStore) -> None:
        self._store = store

    def create_conversation(
        self,
        *,
        awb: str,
        ndr_reason: NDRReasonCode | str,
        customer_language: CustomerLanguage | str | None = None,
        current_step: str = "initial",
        structured_outcome: dict[str, Any] | None = None,
        conversation_id: str | None = None,
    ) -> Conversation:
        """Create and persist a new active conversation for a shipment AWB."""
        conv_id = (
            _validate_id(conversation_id, "conversation_id")
            if conversation_id is not None
            else str(uuid4())
        )
        clean_awb = _validate_awb(awb)
        clean_reason = _validate_reason(ndr_reason)
        clean_lang = _validate_language(customer_language)
        clean_step = _validate_step(current_step)

        conversation = self._store.create_conversation(
            conversation_id=conv_id,
            awb=clean_awb,
            ndr_reason=clean_reason,
            customer_language=clean_lang,
            conversation_status=ConversationStatus.ACTIVE,
            current_step=clean_step,
            structured_outcome=structured_outcome,
        )
        logger.info(
            "Created conversation id=%s awb=%s reason=%s status=%s",
            conversation.conversation_id,
            conversation.awb,
            conversation.ndr_reason.value,
            conversation.conversation_status.value,
        )
        return conversation

    def get_conversation(self, conversation_id: str) -> Conversation:
        """Retrieve a conversation by ID or raise `NotFoundError`."""
        conv_id = _validate_id(conversation_id, "conversation_id")
        conversation = self._store.get_conversation(conv_id)
        if conversation is None:
            raise NotFoundError(
                message=f"Conversation '{conv_id}' was not found.",
                details={"conversation_id": conv_id},
            )
        return conversation

    def add_customer_message(
        self,
        conversation_id: str,
        message_text: str,
        *,
        detected_intent: str | None = None,
        message_id: str | None = None,
        client_message_id: str | None = None,
        processing_status: str | None = "completed",
    ) -> Message:
        """Append a customer message to an existing conversation."""
        return self._add_message(
            conversation_id=conversation_id,
            sender=MessageSender.CUSTOMER,
            message_text=message_text,
            detected_intent=detected_intent,
            message_id=message_id,
            client_message_id=client_message_id,
            processing_status=processing_status,
        )

    def get_or_create_customer_message_for_processing(
        self,
        conversation_id: str,
        message_text: str,
        *,
        client_message_id: str | None = None,
    ) -> tuple[Message, bool]:
        """Atomically persist a pending customer message or resume a previously failed one."""
        conv_id = _validate_id(conversation_id, "conversation_id")
        clean_client_id = (
            _validate_id(client_message_id, "client_message_id")
            if client_message_id is not None
            else None
        )
        if clean_client_id is not None and is_phone_like_client_id(clean_client_id):
            raise ValidationFailedError(
                message="client_message_id must not resemble a phone number.",
                details={"field": "client_message_id"},
            )
        clean_text = _validate_message_text(message_text)
        return self._store.get_or_create_customer_message_for_processing(
            message_id=str(uuid4()),
            conversation_id=conv_id,
            message_text=clean_text,
            client_message_id=clean_client_id,
        )

    def update_message_intent(
        self,
        message_id: str,
        detected_intent: str | None,
        *,
        processing_status: str | None = "completed",
    ) -> None:
        """Update `detected_intent` (and mark `processing_status`) on a persisted message."""
        clean_msg_id = _validate_id(message_id, "message_id")
        clean_intent = _validate_optional_intent(detected_intent)
        self._store.update_message_intent(
            clean_msg_id,
            clean_intent,
            processing_status=processing_status,
        )

    def add_agent_message(
        self,
        conversation_id: str,
        message_text: str,
        *,
        detected_intent: str | None = None,
        message_id: str | None = None,
    ) -> Message:
        """Append an agent message to an existing conversation."""
        return self._add_message(
            conversation_id=conversation_id,
            sender=MessageSender.AGENT,
            message_text=message_text,
            detected_intent=detected_intent,
            message_id=message_id,
        )

    def add_operator_message(
        self,
        conversation_id: str,
        message_text: str,
        *,
        detected_intent: str | None = None,
        message_id: str | None = None,
    ) -> Message:
        """Append a human operator message to an existing conversation."""
        return self._add_message(
            conversation_id=conversation_id,
            sender=MessageSender.OPERATOR,
            message_text=message_text,
            detected_intent=detected_intent,
            message_id=message_id,
        )

    def claim_processing(
        self,
        conversation_id: str,
        actor: str,
        *,
        lease_seconds: float = 90.0,
        owner_id: str | None = None,
    ) -> Conversation:
        """Atomically claim turn processing (`ai` or `operator`)."""
        conv_id = _validate_id(conversation_id, "conversation_id")
        return self._store.claim_processing(
            conv_id,
            actor,
            lease_seconds=lease_seconds,
            owner_id=owner_id,
        )

    def renew_processing(
        self,
        conversation_id: str,
        actor: str,
        *,
        lease_seconds: float = 90.0,
        owner_id: str | None = None,
    ) -> bool:
        """Extend turn processing lease if still owned by `(actor, owner_id)`."""
        conv_id = _validate_id(conversation_id, "conversation_id")
        return self._store.renew_processing(
            conv_id,
            actor,
            lease_seconds=lease_seconds,
            owner_id=owner_id,
        )

    def release_processing(
        self,
        conversation_id: str,
        actor: str,
        *,
        owner_id: str | None = None,
    ) -> None:
        """Release a turn processing lease if owned by `(actor, owner_id)`."""
        conv_id = _validate_id(conversation_id, "conversation_id")
        self._store.release_processing(conv_id, actor, owner_id=owner_id)

    def mutate_conversation(
        self,
        conversation_id: str,
        mutator: Any,
    ) -> Conversation:
        """Run an atomic conversation update inside `BEGIN IMMEDIATE`."""
        conv_id = _validate_id(conversation_id, "conversation_id")
        return self._store.mutate_conversation(conv_id, mutator)

    def _add_message(
        self,
        *,
        conversation_id: str,
        sender: MessageSender,
        message_text: str,
        detected_intent: str | None,
        message_id: str | None,
        client_message_id: str | None = None,
        processing_status: str | None = None,
    ) -> Message:
        conv_id = _validate_id(conversation_id, "conversation_id")
        msg_id = _validate_id(message_id, "message_id") if message_id is not None else str(uuid4())
        clean_client_id = (
            _validate_id(client_message_id, "client_message_id")
            if client_message_id is not None
            else None
        )
        if clean_client_id is not None and is_phone_like_client_id(clean_client_id):
            raise ValidationFailedError(
                message="client_message_id must not resemble a phone number.",
                details={"field": "client_message_id"},
            )
        clean_text = _validate_message_text(message_text)
        clean_intent = _validate_optional_intent(detected_intent)

        message = self._store.add_message(
            message_id=msg_id,
            conversation_id=conv_id,
            sender=sender,
            message_text=clean_text,
            detected_intent=clean_intent,
            client_message_id=clean_client_id,
            processing_status=processing_status,
        )
        # Never log message_text — only identifiers and metadata.
        logger.info(
            "Recorded message id=%s conversation_id=%s sender=%s",
            message.message_id,
            message.conversation_id,
            message.sender.value,
        )
        return message

    def get_message_history(self, conversation_id: str) -> list[Message]:
        """Return ordered message history for a conversation."""
        conv_id = _validate_id(conversation_id, "conversation_id")
        return self._store.list_messages(conv_id)

    def update_conversation_status(
        self,
        conversation_id: str,
        *,
        conversation_status: ConversationStatus | str | None = None,
        current_step: str | None = None,
        structured_outcome: dict[str, Any] | None = None,
        clear_outcome: bool = False,
    ) -> Conversation:
        """Update conversation status, current step, and/or structured outcome."""
        conv_id = _validate_id(conversation_id, "conversation_id")
        if (
            conversation_status is None
            and current_step is None
            and structured_outcome is None
            and not clear_outcome
        ):
            raise ValidationFailedError(
                message="Provide at least one field to update.",
                details={"allowed_fields": ["conversation_status", "current_step", "structured_outcome"]},
            )

        clean_status = (
            _validate_status(conversation_status) if conversation_status is not None else None
        )
        clean_step = _validate_step(current_step) if current_step is not None else None
        update_outcome = clear_outcome or structured_outcome is not None

        updated = self._store.update_conversation(
            conv_id,
            conversation_status=clean_status,
            current_step=clean_step,
            structured_outcome=None if clear_outcome else structured_outcome,
            update_outcome=update_outcome,
        )
        logger.info(
            "Updated conversation id=%s status=%s step=%s",
            updated.conversation_id,
            updated.conversation_status.value,
            updated.current_step,
        )
        return updated


@lru_cache(maxsize=1)
def get_conversation_service() -> ConversationService:
    """Return a cached `ConversationService` using PostgreSQL if DATABASE_URL is set, else SQLite."""
    settings = get_settings()
    return ConversationService(get_conversation_store(settings.conversations_db_path))
