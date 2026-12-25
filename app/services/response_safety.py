"""
Deterministic outgoing response safety filter for Dellivery Rescue AI.

Blocks:
- Unsupported promises: refunds, discounts, coupons, cashback, free delivery,
  compensation, or vouchers.
- Unverified completion claims (e.g., claiming a shipment was rescheduled,
  updated, cancelled, or that payment was completed without TMS confirmation).
"""

import re

from app.models.conversation import CustomerLanguage

# Forbidden promise patterns across English, Hindi, Hinglish, and Tamil.
_UNSUPPORTED_PROMISE_PATTERNS = (
    re.compile(r"(?i)\b(refund|money\s+back|reimburs\w*|cashback|coupon|discount|voucher|compensat\w*)\b"),
    re.compile(r"(?i)\b\d{1,2}\s*%\s*off\b"),
    re.compile(r"(?i)\bfree\s+delivery\b"),
    re.compile(r"(रिफंड|पैसे\s+वापस|छूट|डिस्काउंट|मुआवजा|कूपन|कैशबैक|फ्री\s+डिलीवरी)"),
    re.compile(r"(தள்ளுபடி|பணத்தைத்?\s*திருப்பி|இலவச\s+டெலிவரி)"),
)

# Forbidden claims that a TMS write has already finished when unconfirmed.
_UNVERIFIED_ACTION_PATTERNS = (
    re.compile(r"(?i)\b(has\s+been|have|is\s+now)\s+(rescheduled|rebooked|updated|cancelled|canceled|opted\s+out|marked\s+(as\s+)?rto)\b"),
    re.compile(r"(?i)\b(successfully\s+)?(rescheduled|cancelled|canceled|updated\s+your\s+address|marked\s+for\s+return)\b"),
)

# Forbidden claims that online payment is ALREADY completed (e.g., when PREPAID_PENDING).
_PAYMENT_COMPLETED_PATTERNS = (
    re.compile(r"(?i)\bpayment\s+(is\s+|has\s+been\s+)?(completed|received|confirmed|settled|successful|paid)\b"),
    re.compile(r"(?i)\bpaid\s+successfully\b"),
)

_SAFE_POLICY_FALLBACK: dict[CustomerLanguage, str] = {
    CustomerLanguage.EN: (
        "I cannot offer refunds, discounts, or free delivery, and I can only confirm updates "
        "after they are verified. Would you like to schedule a reattempt, update your address, "
        "switch to online payment, or request a return?"
    ),
    CustomerLanguage.HI: (
        "मैं रिफंड, छूट या फ्री डिलीवरी का वादा नहीं कर सकता, और सत्यापन के बाद ही अपडेट "
        "की पुष्टि कर सकता हूँ। क्या आप दोबारा डिलीवरी, पता अपडेट, ऑनलाइन भुगतान या "
        "रिटर्न का अनुरोध करना चाहेंगे?"
    ),
    CustomerLanguage.HINGLISH: (
        "Main refund, discount ya free delivery promise nahi kar sakta, aur verification ke "
        "baad hi update confirm kar sakta hoon. Kya aap reattempt, address update, online "
        "payment ya return chahenge?"
    ),
    CustomerLanguage.TA: (
        "என்னால் தள்ளுபடி, பணம் திருப்பித் தருதல் அல்லது இலவச டெலிவரி உறுதியளிக்க முடியாது. "
        "மீண்டும் டெலிவரி, முகவரி மாற்றம், ஆன்லைன் கட்டணம் அல்லது திரும்ப அனுப்புதல் வேண்டுமா?"
    ),
}

_SAFE_UNCONFIRMED_FALLBACK: dict[CustomerLanguage, str] = {
    CustomerLanguage.EN: (
        "No delivery change has been executed yet. Please confirm how you would like to proceed "
        "so we can submit your request."
    ),
    CustomerLanguage.HI: (
        "अभी डिलीवरी में कोई बदलाव नहीं किया गया है। कृपया पुष्टि करें कि आप कैसे आगे बढ़ना चाहते हैं।"
    ),
    CustomerLanguage.HINGLISH: (
        "Abhi delivery mein koi change execute nahi hua hai. Please confirm karein ki aap kaise "
        "proceed karna chahte hain."
    ),
    CustomerLanguage.TA: (
        "இன்னும் டெலிவரியில் எந்த மாற்றமும் செய்யப்படவில்லை. எப்படி தொடர வேண்டும் என்பதை உறுதிப்படுத்தவும்."
    ),
}


def has_unsupported_promise(text: str) -> bool:
    """Return True if text promises refunds, discounts, coupons, or compensation."""
    return any(pattern.search(text) for pattern in _UNSUPPORTED_PROMISE_PATTERNS)


def has_unverified_completion_claim(text: str) -> bool:
    """Return True if text claims a TMS mutation already completed."""
    return any(pattern.search(text) for pattern in _UNVERIFIED_ACTION_PATTERNS)


def has_payment_completed_claim(text: str) -> bool:
    """Return True if text falsely claims payment has already completed."""
    return any(pattern.search(text) for pattern in _PAYMENT_COMPLETED_PATTERNS)


def enforce_response_safety(
    reply: str,
    language: CustomerLanguage,
    *,
    action_confirmed: bool = False,
    payment_completed: bool = False,
) -> tuple[str, bool]:
    """
    Validate an outgoing agent reply against policy rules.

    Returns `(safe_reply, was_blocked)`.
    """
    if has_unsupported_promise(reply):
        return _SAFE_POLICY_FALLBACK[language], True

    if not payment_completed and has_payment_completed_claim(reply):
        return _SAFE_POLICY_FALLBACK[language], True

    if not action_confirmed and has_unverified_completion_claim(reply):
        return _SAFE_UNCONFIRMED_FALLBACK[language], True

    return reply, False
