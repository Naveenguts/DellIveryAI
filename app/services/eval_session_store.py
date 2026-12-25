"""
In-memory, thread-safe store binding evaluation `conversation_id`s to their
request-supplied TMS API keys.

Security guarantees:
- Raw TMS API keys are NEVER written to SQLite, disk, logs, or HTTP responses.
- Each evaluation session stays strictly isolated to the key supplied when it started.
- Keys do not survive process restarts by design; callers must start a new evaluation
  session rather than silently falling back to a global environment key.
"""

from functools import lru_cache
import hashlib
from threading import RLock


class EvalSessionKeyStore:
    """Thread-safe in-memory mapping from `conversation_id` to TMS API key."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._keys: dict[str, str] = {}

    def bind(self, conversation_id: str, api_key: str) -> None:
        """Bind a non-empty TMS API key to an evaluation conversation ID."""
        conv_id = conversation_id.strip()
        cleaned_key = api_key.strip()
        if not conv_id:
            raise ValueError("conversation_id must not be blank.")
        if not cleaned_key:
            raise ValueError("api_key must not be blank.")
        with self._lock:
            self._keys[conv_id] = cleaned_key

    def get(self, conversation_id: str) -> str | None:
        """Return the TMS API key bound to `conversation_id`, or None if missing."""
        conv_id = conversation_id.strip()
        with self._lock:
            return self._keys.get(conv_id)

    def delete(self, conversation_id: str) -> None:
        """Remove the key binding for a conversation ID if present."""
        conv_id = conversation_id.strip()
        with self._lock:
            self._keys.pop(conv_id, None)

    def fingerprint(self, conversation_id: str) -> str | None:
        """Return a short SHA-256 prefix of the bound key for safe diagnostic logging."""
        key = self.get(conversation_id)
        if key is None:
            return None
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]

    def clear(self) -> None:
        """Clear all in-memory session key bindings (primarily for tests)."""
        with self._lock:
            self._keys.clear()


@lru_cache(maxsize=1)
def get_eval_session_key_store() -> EvalSessionKeyStore:
    """Return the process-wide in-memory `EvalSessionKeyStore`."""
    return EvalSessionKeyStore()
