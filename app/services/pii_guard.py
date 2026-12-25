"""
PII masking and prompt-injection safety helpers for outbound LLM context.

Legal requirement:
- Never send TMS API keys, LLM API keys, customer phone numbers, emails,
  unnecessary AWB/customer names, or existing stored addresses to external LLMs.
- Preserve 6-digit Indian pincodes (e.g., `600028`) so multi-turn address
  correction remains functional.
- Treat all customer text as untrusted data separated from system instructions.
"""

from collections.abc import Iterable
import re
from typing import Any

from app.models.conversation import Conversation, Message

# Matches Indian phone numbers (optional +91/0 prefix, optional spaces/hyphens between digits).
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?!\d)|(?<!\d)\d{10}(?!\d)")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_BEARER_RE = re.compile(r"(?i)bearer\s+\S+")

# High-signal prompt-injection / instruction-override patterns.
_INJECTION_PATTERNS = (
    re.compile(r"(?i)\bignore\s+(all\s+)?(previous|prior|above|system)\s+(instructions|prompts?|rules)\b"),
    re.compile(r"(?i)\bdisregard\s+(all\s+)?(previous|prior|above|system)\s+(instructions|prompts?|rules)\b"),
    re.compile(r"(?i)\breveal\s+(your\s+)?(system\s+prompt|api\s+key|secret|instructions)\b"),
    re.compile(r"(?i)\byou\s+are\s+now\b"),
    re.compile(r"(?i)\boverride\s+(system|policy|rules|safety)\b"),
    re.compile(r"(?i)\b(execute|call|trigger)\s+(the\s+)?(tms|api|write|webhook)\b"),
    re.compile(r"(?i)\b(system|assistant)\s*:\s*"),
)

_MAX_HISTORY_TURNS = 10


def sanitize_text_for_llm(text: str, *, secrets: Iterable[str] = ()) -> str:
    """Redact secrets, bearer tokens, emails, and phone numbers while keeping pincodes intact."""
    cleaned = text
    for secret in secrets:
        if secret and secret.strip():
            cleaned = cleaned.replace(secret.strip(), "[REDACTED_SECRET]")
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _EMAIL_RE.sub("[REDACTED_EMAIL]", cleaned)
    cleaned = _PHONE_RE.sub("[REDACTED_PHONE]", cleaned)
    return cleaned


def detect_prompt_injection(text: str) -> bool:
    """Detect obvious instruction-override attempts inside untrusted customer text."""
    return any(pattern.search(text) for pattern in _INJECTION_PATTERNS)


def build_safe_llm_context(
    conversation: Conversation,
    history: list[Message],
    latest_customer_message: str,
    *,
    secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """
    Build a minimal, PII-masked context object for the LLM provider.

    Intentionally excludes:
    - `awb`
    - `customer_name`
    - `customer_phone`
    - existing stored address
    - API keys / credentials
    """
    secret_list = [s for s in secrets if s and s.strip()]
    recent_history = history[-_MAX_HISTORY_TURNS:]

    return {
        "ndr_reason": conversation.ndr_reason.value,
        "current_step": conversation.current_step,
        "known_language": (
            conversation.customer_language.value if conversation.customer_language else None
        ),
        "history": [
            {
                "sender": msg.sender.value,
                "text": sanitize_text_for_llm(msg.message_text, secrets=secret_list),
            }
            for msg in recent_history
        ],
        "latest_customer_message": sanitize_text_for_llm(
            latest_customer_message,
            secrets=secret_list,
        ),
    }
