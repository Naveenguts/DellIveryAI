"""
Centralized logging setup for the backend.

Important project note (from client_brief.md & kickoff_transcript.md):
- Legal forbids sending customer phone numbers or addresses to third-party AI logs.
- Keep logs focused on metadata (request ID, status code, NDR ID, action type)
  rather than raw customer PII as the project grows.
"""

import logging
import re
import sys

# Matches standalone 10-digit phone numbers (with optional +91 prefix) while
# leaving AWBs, NDR IDs, UUIDs, timestamps, and numeric counts intact.
_PHONE_PATTERN = re.compile(r"(?<!\w)(?:\+91[\s-]?)?\d{10}(?!\w)")


def redact_phone_numbers(text: str) -> str:
    """Replace 10-digit phone numbers with a safe placeholder."""
    return _PHONE_PATTERN.sub("[REDACTED_PHONE]", text)


class PIIRedactionFilter(logging.Filter):
    """Best-effort log filter to prevent phone numbers from reaching log output."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            formatted = record.getMessage()
        except Exception:
            return True
        sanitized = redact_phone_numbers(formatted)
        if sanitized != formatted:
            record.msg = sanitized
            record.args = ()
        return True


def configure_logging(log_level: str = "INFO") -> None:
    """Configure readable console logging for development and production."""
    level = getattr(logging, log_level.upper(), logging.INFO)

    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(PIIRedactionFilter())

    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[handler],
        force=True,  # Ensure our format replaces any default root logger config
    )
