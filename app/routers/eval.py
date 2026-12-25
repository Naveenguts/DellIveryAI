"""
FastAPI router for the official Challenge Evaluation API.

Routes (mounted directly under `/api/eval`):
- POST /api/eval/conversations
- POST /api/eval/conversations/{conversation_id}/messages
"""

from fastapi import APIRouter, Depends, status

from app.models.eval import (
    EvalSendMessageRequest,
    EvalSendMessageResponse,
    EvalStartConversationRequest,
    EvalStartConversationResponse,
)
from app.services.conversation_service import ConversationService, get_conversation_service
from app.services.eval_service import EvalService
from app.services.eval_session_store import (
    EvalSessionKeyStore,
    get_eval_session_key_store,
)

router = APIRouter(tags=["Evaluation API"])


def get_eval_service(
    conversation_service: ConversationService = Depends(get_conversation_service),
    session_keys: EvalSessionKeyStore = Depends(get_eval_session_key_store),
) -> EvalService:
    """FastAPI dependency returning an `EvalService` wired to shared stores."""
    return EvalService(
        conversation_service=conversation_service,
        session_keys=session_keys,
    )


@router.post(
    "/conversations",
    response_model=EvalStartConversationResponse,
    status_code=status.HTTP_200_OK,
    summary="Start a challenge evaluation conversation for an AWB",
)
async def start_eval_conversation(
    payload: EvalStartConversationRequest,
    service: EvalService = Depends(get_eval_service),
) -> EvalStartConversationResponse:
    """Validate shipment/NDR via the supplied TMS API key and send initial outreach."""
    return await service.start_conversation(
        awb=payload.awb,
        tms_api_key=payload.tms_api_key,
    )


@router.post(
    "/conversations/{conversation_id}/messages",
    response_model=EvalSendMessageResponse,
    status_code=status.HTTP_200_OK,
    summary="Continue a challenge evaluation conversation",
)
async def continue_eval_conversation(
    conversation_id: str,
    payload: EvalSendMessageRequest,
    service: EvalService = Depends(get_eval_service),
) -> EvalSendMessageResponse:
    """Process one customer message synchronously through `NDRWorkflowService`."""
    return await service.send_message(
        conversation_id=conversation_id,
        text=payload.text,
    )
