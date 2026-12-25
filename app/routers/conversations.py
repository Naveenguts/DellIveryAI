"""
FastAPI router for Step 1 conversation management endpoints.

Routes (mounted under `/api/v1`):
- POST /api/v1/conversations
- GET  /api/v1/conversations/{conversation_id}
- GET  /api/v1/conversations/{conversation_id}/messages
"""

from fastapi import APIRouter, Depends, Request, Response, status

from app.core.auth import (
    AuthenticatedOperator,
    is_auth_enforced,
    issue_customer_token,
    require_conversation_access,
    require_customer_or_operator,
)
from app.core.config import get_settings
from app.core.exceptions import AppError
from app.core.rate_limit import InboundRateLimiter, resolve_client_ip
from app.models.agent import ActionResult, SendMessageRequest, SendMessageResponse
from app.models.conversation import (
    Conversation,
    CreateConversationRequest,
    MessageListResponse,
)
from app.services.conversation_service import (
    ConversationService,
    get_conversation_service,
)
from app.services.ndr_workflow import (
    NDRWorkflowService,
    get_ndr_workflow_service,
)

router = APIRouter(prefix="/conversations", tags=["Conversations"])
_customer_bootstrap_limiter = InboundRateLimiter(max_requests=10, window_seconds=60.0)


@router.post(
    "/customer-sessions",
    response_model=Conversation,
    status_code=status.HTTP_201_CREATED,
    summary="Bootstrap a customer chat session with a short-lived conversation-scoped token",
)
def bootstrap_customer_session(
    payload: CreateConversationRequest,
    request: Request,
    response: Response,
    service: ConversationService = Depends(get_conversation_service),
) -> Conversation:
    """
    Create a fresh customer conversation and return a short-lived HMAC-signed
    `X-Customer-Session-Token` scoped strictly to that conversation.

    - Does NOT require or return an operator token.
    - Always ignores client-supplied `conversation_id` to prevent hijacking/collision.
    - Fails closed in production if `CUSTOMER_SESSION_SECRET` is missing.
    - Protected by a stricter per-IP inbound rate limit (10 req/min).
    """
    cfg = get_settings()
    client_ip = resolve_client_ip(request, trust_proxy_headers=cfg.trust_proxy_headers)
    allowed, retry_after = _customer_bootstrap_limiter.check(client_ip)
    if not allowed:
        response.headers["Retry-After"] = str(retry_after)
        raise AppError(
            message="Too many customer session requests. Please try again shortly.",
            error_code="RATE_LIMITED",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            details={"retry_after": retry_after},
        )

    if is_auth_enforced() and not (cfg.customer_session_secret or "").strip():
        raise AppError(
            message="Customer session authentication is not configured on the server.",
            error_code="CUSTOMER_AUTH_NOT_CONFIGURED",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    created = service.create_conversation(
        conversation_id=None,  # Always generate a fresh server-side UUID.
        awb=payload.awb,
        ndr_reason=payload.ndr_reason,
        customer_language=payload.customer_language,
        current_step=payload.current_step,
        structured_outcome=payload.structured_outcome,
    )
    cust_token = issue_customer_token(created.conversation_id)
    if cust_token:
        response.headers["X-Customer-Session-Token"] = cust_token
    return created


@router.post(
    "",
    response_model=Conversation,
    status_code=status.HTTP_201_CREATED,
    summary="Create a conversation for an AWB",
)
def create_conversation(
    payload: CreateConversationRequest,
    response: Response,
    _principal: AuthenticatedOperator = Depends(require_conversation_access),
    service: ConversationService = Depends(get_conversation_service),
) -> Conversation:
    """Create and persist a new active NDR conversation record."""
    created = service.create_conversation(
        conversation_id=payload.conversation_id,
        awb=payload.awb,
        ndr_reason=payload.ndr_reason,
        customer_language=payload.customer_language,
        current_step=payload.current_step,
        structured_outcome=payload.structured_outcome,
    )
    cust_token = issue_customer_token(created.conversation_id)
    if cust_token:
        response.headers["X-Customer-Session-Token"] = cust_token
    return created


@router.get(
    "/{conversation_id}",
    response_model=Conversation,
    summary="Retrieve a conversation by ID",
)
def get_conversation(
    conversation_id: str,
    service: ConversationService = Depends(get_conversation_service),
) -> Conversation:
    """Fetch a persisted conversation record by `conversation_id`."""
    return service.get_conversation(conversation_id)


@router.get(
    "/{conversation_id}/messages",
    response_model=MessageListResponse,
    summary="Retrieve conversation message history",
)
def get_conversation_messages(
    conversation_id: str,
    service: ConversationService = Depends(get_conversation_service),
) -> MessageListResponse:
    """Fetch ordered customer and agent message history for a conversation."""
    messages = service.get_message_history(conversation_id)
    return MessageListResponse(
        conversation_id=conversation_id.strip(),
        total_messages=len(messages),
        messages=messages,
    )


@router.post(
    "/{conversation_id}/messages",
    response_model=SendMessageResponse,
    response_model_exclude_none=True,
    summary="Process a customer message through the deterministic NDR workflow",
)
async def send_customer_message(
    conversation_id: str,
    payload: SendMessageRequest,
    _principal: AuthenticatedOperator = Depends(require_customer_or_operator),
    workflow_service: NDRWorkflowService = Depends(get_ndr_workflow_service),
) -> SendMessageResponse:
    """
    Process a customer message using `NDRWorkflowService`:
    - Persists customer and agent messages via `ConversationService`.
    - Enforces deterministic slot validation, explicit confirmation, opt-out,
      response safety, and idempotent tool execution via `TMSService`.
    """
    turn = await workflow_service.process_message(
        conversation_id,
        payload.text,
        client_message_id=payload.client_message_id,
    )
    action_result = (
        ActionResult(
            tool_executed=turn.tool_executed,
            operation_id=turn.operation_id,
            status=turn.tms_result_status,
            payment_mode=turn.payment_mode,
        )
        if turn.tool_executed is not None
        else None
    )
    return SendMessageResponse(
        conversation_id=turn.conversation_id,
        detected_intent=turn.detected_intent,
        detected_language=turn.detected_language,
        confidence=turn.confidence,
        agent_reply=turn.agent_reply,
        conversation_status=turn.conversation_status,
        workflow_stage=turn.workflow_stage,
        action_result=action_result,
    )
