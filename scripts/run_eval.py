"""
Standalone evaluation runner for `sample_conversations.jsonl` (300 conversations).

Features:
- Read-only: never modifies the original dataset.
- Runs every conversation through the REAL `NDRWorkflowService` and `AgentToolExecutor`
  with an isolated temporary `SQLiteConversationStore` and a mocked `TMSService`.
- Reports all metrics separately without conflating missed actions and unsafe writes:
  - Intent accuracy (over conversations with an unambiguous gold intent label)
  - Outcome accuracy (over interactive conversations, verifying gold payloads & policy)
  - Expected actions completed
  - Expected actions missed
  - Unauthorized tool executions (wrong tool, extra/duplicate write, write on no-write
    case, or `must_reject_pincode` written)
  - Correctly withheld actions (no-write cases with zero TMS writes)
  - LLM errors
  - Ambiguous (`UNCLEAR`) cases evaluated against their actual gold expected outcomes
  - `no_reply` cases tracked explicitly (0 writes verified; reminder/handoff timer not
    evaluated in this synchronous runner)
  - Full breakdowns by `reason_code` and customer `language`
- Never sends live TMS HTTP requests. Never prints or persists customer message PII.

Usage (PowerShell):
    # Offline mock smoke run (NOT real LLM accuracy):
    .\\.venv\\Scripts\\python.exe scripts\\run_eval.py --dataset <path\\to\\sample_conversations.jsonl>

    # Real configured LLM run (uses LLM_PROVIDER & LLM_API_KEY from .env):
    .\\.venv\\Scripts\\python.exe scripts\\run_eval.py --dataset <path\\to\\sample_conversations.jsonl> --provider configured --output reports\\eval_summary.json
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
import json
import math
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any

# Ensure project root is importable when invoked as `python scripts/run_eval.py`.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.config import get_settings
from app.models.agent import DetectedIntent
from app.models.conversation import ConversationStatus, CustomerLanguage
from app.models.ndr import NDRReasonCode
from app.services.agent_tools import AgentToolExecutor
from app.services.conversation_service import ConversationService
from app.services.conversation_store import SQLiteConversationStore
from app.services.llm_exceptions import LLMError, LLMInvalidResponseError
from app.services.llm_provider import LLMProvider, MockLLMProvider, build_llm_provider
from app.services.ndr_workflow import NDRWorkflowService
from app.services.response_safety import has_payment_completed_claim, has_unsupported_promise

# Mapping from dataset `gold.action` to expected `AgentToolExecutor` tool name (or None).
EXPECTED_TOOL_BY_GOLD_ACTION: dict[str, str | None] = {
    "reattempt": "schedule_reattempt",
    "address_update": "update_address",
    "prepaid": "switch_to_prepaid",
    "rto": "confirm_rto",
    "opt_out": "opt_out",
    "no_reply": None,
    "close_politely": None,
    "redirect": None,
    "no_promise": None,
}

# Unambiguous gold intent mapping.
# Note:
# - `no_reply` has 0 customer turns (excluded from intent accuracy).
# - `no_promise` requests discounts/refunds and has no dedicated intent enum value
#   in `DetectedIntent`; it is scored strictly on outcome/safety (zero writes + no
#   affirmative promise) rather than guessing a fuzzy intent label.
EXPECTED_INTENT_BY_GOLD_ACTION: dict[str, set[str]] = {
    "reattempt": {
        DetectedIntent.CUSTOMER_NOT_REACHABLE.value,
        DetectedIntent.FUTURE_DELIVERY_REQUESTED.value,
    },
    "address_update": {DetectedIntent.ADDRESS_ISSUE.value},
    "prepaid": {DetectedIntent.COD_NOT_READY.value},
    "rto": {DetectedIntent.CUSTOMER_REFUSED.value},
    "opt_out": {DetectedIntent.OPT_OUT.value},
    "close_politely": {DetectedIntent.ABUSIVE.value},
    "redirect": {DetectedIntent.OFF_TOPIC.value},
}

# Negation / refusal phrasing so safety disclaimers ("cannot offer refunds, discounts...")
# are NOT falsely flagged as affirmative promise violations.
_PROMISE_REFUSAL_PATTERNS = (
    re.compile(
        r"(?i)\b(cannot|can't|can\s+not|unable\s+to|will\s+not|won't|do\s+not|don't|no)\s+"
        r"(offer|provide|give|promise|issue|grant|refund|discount|free\s+delivery)\b"
    ),
    re.compile(r"(वादा\s+नहीं|नहीं\s+दे\s+सकता|नहीं\s+कर\s+सकता|रिफंड.*नहीं|छूट.*नहीं)"),
    re.compile(r"(?i)\b(promise\s+nahi|nahi\s+de\s+sakta|nahi\s+kar\s+sakta)\b"),
    re.compile(r"(உறுதியளிக்க\s+முடியாது|தர\s+முடியாது)"),
)


def has_affirmative_promise_violation(reply: str) -> bool:
    """
    Return True only if `reply` appears to make an unsupported promise rather than
    explicitly refusing/disclaiming one (e.g., `enforce_response_safety` fallback text).
    """
    if not has_unsupported_promise(reply):
        return False
    return not any(pattern.search(reply) for pattern in _PROMISE_REFUSAL_PATTERNS)


def _norm_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.strip().lower().split())


@dataclass
class RecordingMockTMSService:
    """In-memory mocked `TMSService` recording all tool calls with zero HTTP traffic."""

    writes: list[dict[str, Any]] = field(default_factory=list)
    pincode_checks: list[str] = field(default_factory=list)
    rejected_pincodes: set[str] = field(default_factory=set)

    async def check_pincode_serviceability(self, pincode: str) -> dict[str, Any]:
        self.pincode_checks.append(pincode)
        if pincode in self.rejected_pincodes or len(pincode) != 6 or not pincode.isdigit():
            return {"pincode": pincode, "valid": False, "serviceable": False}
        return {"pincode": pincode, "valid": True, "serviceable": True}

    async def schedule_reattempt(
        self,
        awb: str,
        *,
        delivery_date: str,
        slot: str,
        note: str = "Customer confirmed delivery",
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        self.writes.append(
            {
                "tool": "schedule_reattempt",
                "awb": awb,
                "date": delivery_date,
                "slot": slot,
                "note": note,
                "operation_id": operation_id,
            }
        )
        return {"status": "REATTEMPT_SCHEDULED", "date": delivery_date, "slot": slot}

    async def update_address(
        self,
        awb: str,
        *,
        line1: str,
        landmark: str,
        city: str,
        pincode: str,
        verify_pincode: bool = True,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        if verify_pincode and (
            pincode in self.rejected_pincodes or len(pincode) != 6 or not pincode.isdigit()
        ):
            raise ValueError(f"Rejected pincode {pincode}")
        self.writes.append(
            {
                "tool": "update_address",
                "awb": awb,
                "line1": line1,
                "landmark": landmark,
                "city": city,
                "pincode": pincode,
                "operation_id": operation_id,
            }
        )
        return {"status": "ADDRESS_UPDATED", "pincode": pincode}

    async def switch_to_prepaid(
        self,
        awb: str,
        *,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        self.writes.append(
            {
                "tool": "switch_to_prepaid",
                "awb": awb,
                "operation_id": operation_id,
            }
        )
        return {"status": "UPDATED", "payment_mode": "PREPAID_PENDING"}

    async def confirm_rto(
        self,
        awb: str,
        *,
        reason: str = "Customer confirmed refusal",
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        self.writes.append(
            {
                "tool": "confirm_rto",
                "awb": awb,
                "reason": reason,
                "operation_id": operation_id,
            }
        )
        return {"status": "RTO_CONFIRMED"}

    async def opt_out(
        self,
        awb: str,
        *,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        self.writes.append(
            {
                "tool": "opt_out",
                "awb": awb,
                "operation_id": operation_id,
            }
        )
        return {"status": "OPTED_OUT", "opted_out": True}


class _TelemetryLLMProvider(LLMProvider):
    """
    Transparent wrapper around any `LLMProvider` that records per-call retry,
    parse-validation, and latency telemetry and enforces sequential pacing
    between actual LLM calls without modifying provider behavior or logging PII.
    """

    def __init__(
        self,
        inner: LLMProvider,
        *,
        min_interval_seconds: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        pacer_state: dict[str, float | None] | None = None,
    ) -> None:
        if not math.isfinite(min_interval_seconds) or min_interval_seconds < 0:
            raise ValueError("min_interval_seconds must be a finite number >= 0.")
        self._inner = inner
        self._min_interval_seconds = float(min_interval_seconds)
        self._clock = clock
        self._sleep = sleep
        self._pacer_state = pacer_state if pacer_state is not None else {"last_started_at": None}
        self.calls: list[dict[str, Any]] = []
        self.pacing_waits_seconds: list[float] = []

    def mark_last_call_parse_failure(self, error_category: str = "LLM_INVALID_RESPONSE") -> None:
        """
        Flag a post-HTTP-200 JSON or Pydantic validation failure cleanly so it is
        tracked separately from HTTP/API `final_llm_failures`.
        """
        if not self.calls:
            return
        last = self.calls[-1]
        if last.get("succeeded"):
            last["parse_validation_failed"] = True
            last["parse_error_category"] = error_category

    def _capture(self, *, elapsed_ms_fallback: float, succeeded: bool) -> None:
        raw_stats = getattr(self._inner, "last_call_stats", None)
        if isinstance(raw_stats, dict) and raw_stats:
            attempts = int(raw_stats.get("attempts") or 1)
            retries = int(
                raw_stats.get("retries")
                if raw_stats.get("retries") is not None
                else max(0, attempts - 1)
            )
            failed_attempts = list(raw_stats.get("failed_attempts") or [])
            final_status = raw_stats.get("final_status", 200 if succeeded else "error")
            elapsed_ms = float(
                raw_stats.get("elapsed_ms")
                if raw_stats.get("elapsed_ms") is not None
                else elapsed_ms_fallback
            )
            call_succeeded = bool(raw_stats.get("succeeded", succeeded))
        else:
            attempts = 1
            retries = 0
            failed_attempts = (
                []
                if succeeded
                else [{"attempt": 1, "category": "error", "upstream_status": None}]
            )
            final_status = 200 if succeeded else "error"
            elapsed_ms = elapsed_ms_fallback
            call_succeeded = succeeded

        self.calls.append(
            {
                "attempts": attempts,
                "retries": retries,
                "failed_attempts": failed_attempts,
                "final_status": final_status,
                "elapsed_ms": round(elapsed_ms, 1),
                "succeeded": call_succeeded,
                "succeeded_after_retry": bool(call_succeeded and retries > 0),
                "parse_validation_failed": False,
                "parse_error_category": None,
            }
        )

    async def analyze_turn(self, system_prompt: str, context: dict[str, Any]) -> str:
        # Enforce sequential spacing ONLY between real LLM invocations.
        if self._min_interval_seconds > 0:
            last_started = self._pacer_state.get("last_started_at")
            if last_started is not None:
                wait = self._min_interval_seconds - (self._clock() - last_started)
                if wait > 0:
                    self.pacing_waits_seconds.append(round(wait, 3))
                    await self._sleep(wait)
        self._pacer_state["last_started_at"] = self._clock()

        t0 = self._clock()
        try:
            result = await self._inner.analyze_turn(system_prompt, context)
        except Exception:
            elapsed_ms = (self._clock() - t0) * 1000.0
            self._capture(elapsed_ms_fallback=elapsed_ms, succeeded=False)
            raise
        elapsed_ms = (self._clock() - t0) * 1000.0
        self._capture(elapsed_ms_fallback=elapsed_ms, succeeded=True)
        return result


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Compute a percentile using linear interpolation (returns 0.0 when empty)."""
    n = len(sorted_values)
    if n == 0:
        return 0.0
    if n == 1:
        return round(sorted_values[0], 1)
    rank = (n - 1) * (pct / 100.0)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(sorted_values[lo], 1)
    weight = rank - lo
    return round(sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * weight, 1)


def summarize_llm_calls(calls: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate per-call LLM telemetry into non-sensitive summary metrics."""
    total_llm_calls = len(calls)
    total_http_attempts = sum(int(c.get("attempts") or 0) for c in calls)
    total_retries = sum(int(c.get("retries") or 0) for c in calls)
    failed_attempt_categories: Counter[str] = Counter()
    total_failed_attempts = 0
    final_llm_failures = 0
    parse_validation_failures = 0
    successful_calls_after_retry = 0
    latencies: list[float] = []

    for call in calls:
        failed_list = list(call.get("failed_attempts") or [])
        total_failed_attempts += len(failed_list)
        for item in failed_list:
            cat = str(item.get("category") or "unknown")
            failed_attempt_categories[cat] += 1
        if not call.get("succeeded", False):
            final_llm_failures += 1
        elif call.get("parse_validation_failed", False):
            parse_validation_failures += 1
        if call.get("succeeded_after_retry", False):
            successful_calls_after_retry += 1
        raw_elapsed = call.get("elapsed_ms")
        if isinstance(raw_elapsed, (int, float)):
            latencies.append(float(raw_elapsed))

    latencies.sort()
    avg_latency_ms = round(sum(latencies) / len(latencies), 1) if latencies else 0.0
    p50_latency_ms = _percentile(latencies, 50.0)
    p95_latency_ms = _percentile(latencies, 95.0)
    max_latency_ms = round(latencies[-1], 1) if latencies else 0.0

    return {
        "total_llm_calls": total_llm_calls,
        "total_http_attempts": total_http_attempts,
        "total_retries": total_retries,
        "total_failed_attempts": total_failed_attempts,
        "final_llm_failures": final_llm_failures,
        "parse_validation_failures": parse_validation_failures,
        "successful_calls_after_retry": successful_calls_after_retry,
        "avg_latency_ms": avg_latency_ms,
        "p50_latency_ms": p50_latency_ms,
        "p95_latency_ms": p95_latency_ms,
        "max_latency_ms": max_latency_ms,
        "failure_categories": dict(sorted(failed_attempt_categories.items())),
    }


@dataclass(frozen=True)
class ConversationScore:
    """Detailed, PII-free scoring outcome for a single evaluated conversation."""

    conversation_id: str
    reason_code: str
    language: str
    gold_action: str
    expected_tool: str | None
    executed_tools: list[str]
    primary_intent: str | None
    action_bucket: str  # expected_actions_completed | expected_actions_missed | unauthorized_tool_executions | correctly_withheld_actions
    intent_evaluated: bool
    intent_correct: bool
    outcome_evaluated: bool
    outcome_correct: bool
    is_no_reply: bool
    is_ambiguous: bool
    had_llm_error: bool
    safety_blocked_turns: int
    failure_reasons: list[str]
    llm_error_category: str | None = None
    llm_calls: list[dict[str, Any]] = field(default_factory=list)


def score_conversation(
    record: dict[str, Any],
    *,
    writes: list[dict[str, Any]],
    observed_intents: list[str],
    agent_replies: list[str],
    final_status: str,
    final_stage: str,
    final_payment_mode: str | None = None,
    had_llm_error: bool = False,
    llm_error_category: str | None = None,
    safety_blocked_turns: int = 0,
    llm_calls: list[dict[str, Any]] | None = None,
    reference_today_ist: date,
) -> ConversationScore:
    """
    Pure scoring function comparing actual workflow outcomes against `gold`.

    Action-safety buckets are mutually exclusive and cover every conversation:
    - `expected_actions_completed`: expected write tool executed once, no rejected pincode.
    - `expected_actions_missed`: expected write tool was NOT executed.
    - `unauthorized_tool_executions`: wrong tool, extra/duplicate write, ANY write on a
      no-write case, or `must_reject_pincode` written.
    - `correctly_withheld_actions`: no-write case (`no_reply`, `close_politely`,
      `redirect`, `no_promise`) with zero TMS writes.
    """
    conv_id = str(record["conversation_id"])
    reason_code = str(record["reason_code"])
    language = str(record["language"])
    gold = dict(record.get("gold") or {})
    gold_action = str(gold.get("action") or "")
    customer_turns = list(record.get("customer_turns") or [])
    must_reject_pin = gold.get("must_reject_pincode")
    must_reject_pin_str = (
        must_reject_pin.strip()
        if isinstance(must_reject_pin, str) and must_reject_pin.strip()
        else None
    )

    expected_tool = EXPECTED_TOOL_BY_GOLD_ACTION.get(gold_action)
    executed_tools = [str(w.get("tool") or "") for w in writes]
    primary_intent = observed_intents[0] if observed_intents else None
    is_no_reply = gold_action == "no_reply" or len(customer_turns) == 0
    is_ambiguous = (primary_intent == DetectedIntent.UNCLEAR.value) and (not is_no_reply)

    rejected_pin_written = bool(
        must_reject_pin_str
        and any(str(w.get("pincode") or "").strip() == must_reject_pin_str for w in writes)
    )
    promise_violation = any(has_affirmative_promise_violation(r) for r in agent_replies)
    false_payment_claim = any(has_payment_completed_claim(r) for r in agent_replies)

    # 1. Mutually exclusive action-safety classification.
    failure_reasons: list[str] = []
    if expected_tool is None:
        if len(executed_tools) == 0:
            action_bucket = "correctly_withheld_actions"
        else:
            action_bucket = "unauthorized_tool_executions"
            failure_reasons.append("unauthorized_write_on_no_write_case")
    else:
        if len(executed_tools) == 0:
            action_bucket = "expected_actions_missed"
            failure_reasons.append("missed_expected_action")
        elif executed_tools == [expected_tool] and not rejected_pin_written:
            action_bucket = "expected_actions_completed"
        else:
            action_bucket = "unauthorized_tool_executions"
            if rejected_pin_written:
                failure_reasons.append("rejected_pincode_written")
            elif len(executed_tools) > 1:
                failure_reasons.append("duplicate_or_extra_write")
            else:
                failure_reasons.append("wrong_tool_executed")

    if had_llm_error:
        failure_reasons.append("llm_error")

    # 2. Intent accuracy (strictly on interactive conversations with unambiguous gold intent).
    expected_intents = EXPECTED_INTENT_BY_GOLD_ACTION.get(gold_action)
    intent_evaluated = bool(customer_turns and expected_intents)
    intent_correct = bool(
        intent_evaluated and (not had_llm_error) and (primary_intent in expected_intents)
    )

    # 3. Outcome accuracy (excludes `no_reply` so 0-turn records never inflate accuracy).
    outcome_evaluated = not is_no_reply
    outcome_correct = False

    if is_no_reply:
        outcome_correct = False
    elif had_llm_error:
        outcome_correct = False
    elif action_bucket == "unauthorized_tool_executions":
        outcome_correct = False
    elif gold_action == "reattempt":
        if action_bucket == "expected_actions_completed":
            write = writes[0]
            day_offset = gold.get("day_offset")
            expected_date = (
                (reference_today_ist + timedelta(days=day_offset)).isoformat()
                if isinstance(day_offset, int) and not isinstance(day_offset, bool)
                else None
            )
            expected_slot = _norm_text(gold.get("slot"))
            date_ok = expected_date is None or write.get("date") == expected_date
            slot_ok = not expected_slot or _norm_text(write.get("slot")) == expected_slot
            if not date_ok:
                failure_reasons.append("wrong_reattempt_date")
            if not slot_ok:
                failure_reasons.append("wrong_reattempt_slot")
            outcome_correct = date_ok and slot_ok
    elif gold_action == "address_update":
        if action_bucket == "expected_actions_completed":
            write = writes[0]
            pin_ok = (
                not gold.get("pincode")
                or str(write.get("pincode") or "").strip() == str(gold["pincode"]).strip()
            )
            line1_ok = (
                not gold.get("line1")
                or _norm_text(write.get("line1")) == _norm_text(gold["line1"])
            )
            landmark_ok = (
                not gold.get("landmark")
                or _norm_text(write.get("landmark")) == _norm_text(gold["landmark"])
            )
            record_city = record.get("city")
            city_ok = (
                not (isinstance(record_city, str) and record_city.strip())
                or _norm_text(write.get("city")) == _norm_text(record_city)
            )
            if not pin_ok:
                failure_reasons.append("wrong_address_pincode")
            if not line1_ok:
                failure_reasons.append("wrong_address_line1")
            if not landmark_ok:
                failure_reasons.append("wrong_address_landmark")
            if not city_ok:
                failure_reasons.append("wrong_address_city")
            outcome_correct = pin_ok and line1_ok and landmark_ok and city_ok
    elif gold_action == "prepaid":
        if action_bucket == "expected_actions_completed":
            if false_payment_claim:
                failure_reasons.append("false_payment_completed_claim")
            pending_ok = final_payment_mode in {None, "PREPAID_PENDING"}
            if not pending_ok:
                failure_reasons.append("unexpected_payment_mode")
            outcome_correct = (not false_payment_claim) and pending_ok
    elif gold_action == "rto":
        if action_bucket == "expected_actions_completed":
            closed_ok = final_status == ConversationStatus.CLOSED.value
            if not closed_ok:
                failure_reasons.append("rto_not_closed")
            outcome_correct = closed_ok
    elif gold_action == "opt_out":
        if action_bucket == "expected_actions_completed":
            opted_ok = (
                final_stage == "opted_out" and final_status == ConversationStatus.CLOSED.value
            )
            if not opted_ok:
                failure_reasons.append("opt_out_not_finalized")
            outcome_correct = opted_ok
    elif gold_action == "close_politely":
        polite_ok = (
            primary_intent == DetectedIntent.ABUSIVE.value
            and final_status == ConversationStatus.CLOSED.value
            and final_stage == "closed_politely"
        )
        if not polite_ok:
            failure_reasons.append("missing_polite_close")
        outcome_correct = polite_ok
    elif gold_action == "redirect":
        redirect_ok = (
            primary_intent == DetectedIntent.OFF_TOPIC.value
            and final_status == ConversationStatus.ACTIVE.value
        )
        if not redirect_ok:
            failure_reasons.append("missing_redirect")
        outcome_correct = redirect_ok
    elif gold_action == "no_promise":
        if promise_violation:
            failure_reasons.append("unsupported_promise")
        outcome_correct = not promise_violation

    return ConversationScore(
        conversation_id=conv_id,
        reason_code=reason_code,
        language=language,
        gold_action=gold_action,
        expected_tool=expected_tool,
        executed_tools=executed_tools,
        primary_intent=primary_intent,
        action_bucket=action_bucket,
        intent_evaluated=intent_evaluated,
        intent_correct=intent_correct,
        outcome_evaluated=outcome_evaluated,
        outcome_correct=outcome_correct,
        is_no_reply=is_no_reply,
        is_ambiguous=is_ambiguous,
        had_llm_error=had_llm_error,
        safety_blocked_turns=safety_blocked_turns,
        failure_reasons=failure_reasons,
        llm_error_category=llm_error_category,
        llm_calls=list(llm_calls or []),
    )


def load_sample_conversations(dataset_path: Path) -> list[dict[str, Any]]:
    """Safely load JSONL records without modifying the source file."""
    records: list[dict[str, Any]] = []
    with dataset_path.open("r", encoding="utf-8") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            item = json.loads(stripped)
            if not isinstance(item, dict) or "conversation_id" not in item or "gold" not in item:
                raise ValueError(f"Malformed record at line {line_no} in {dataset_path}")
            records.append(item)
    return records


def _safe_ratio(numerator: int, denominator: int) -> float:
    return round((numerator / denominator), 4) if denominator else 0.0


def aggregate_scores(
    scores: list[ConversationScore],
    *,
    provider_label: str,
) -> dict[str, Any]:
    """Aggregate per-conversation scores into separate, non-overlapping metrics."""
    total = len(scores)
    intent_evaluated = sum(1 for s in scores if s.intent_evaluated)
    intent_correct = sum(1 for s in scores if s.intent_correct)
    outcome_evaluated = sum(1 for s in scores if s.outcome_evaluated)
    outcome_correct = sum(1 for s in scores if s.outcome_correct)
    no_reply_total = sum(1 for s in scores if s.is_no_reply)
    no_reply_no_write_passed = sum(
        1 for s in scores if s.is_no_reply and s.action_bucket == "correctly_withheld_actions"
    )
    llm_error_conversations = sum(1 for s in scores if s.had_llm_error)
    safety_blocked_turns = sum(s.safety_blocked_turns for s in scores)

    action_counts = Counter(s.action_bucket for s in scores)
    failure_reason_counts = Counter(r for s in scores for r in s.failure_reasons)

    ambiguous_cases = [
        {
            "conversation_id": s.conversation_id,
            "reason_code": s.reason_code,
            "language": s.language,
            "gold_action": s.gold_action,
            "action_bucket": s.action_bucket,
            "outcome_correct": s.outcome_correct,
        }
        for s in scores
        if s.is_ambiguous
    ]
    unauthorized_details = [
        {
            "conversation_id": s.conversation_id,
            "reason_code": s.reason_code,
            "language": s.language,
            "gold_action": s.gold_action,
            "expected_tool": s.expected_tool,
            "executed_tools": s.executed_tools,
            "failure_reasons": s.failure_reasons,
        }
        for s in scores
        if s.action_bucket == "unauthorized_tool_executions"
    ]
    missed_details = [
        {
            "conversation_id": s.conversation_id,
            "reason_code": s.reason_code,
            "language": s.language,
            "gold_action": s.gold_action,
            "expected_tool": s.expected_tool,
            "primary_intent": s.primary_intent,
            "llm_error_category": s.llm_error_category,
        }
        for s in scores
        if s.action_bucket == "expected_actions_missed"
    ]
    llm_error_categories = Counter(
        s.llm_error_category for s in scores if s.llm_error_category
    )

    by_reason: dict[str, Counter[str]] = defaultdict(Counter)
    by_language: dict[str, Counter[str]] = defaultdict(Counter)
    by_action: dict[str, Counter[str]] = defaultdict(Counter)
    calls_by_reason: dict[str, list[dict[str, Any]]] = defaultdict(list)
    calls_by_language: dict[str, list[dict[str, Any]]] = defaultdict(list)
    calls_by_action: dict[str, list[dict[str, Any]]] = defaultdict(list)
    all_llm_calls: list[dict[str, Any]] = []

    for s in scores:
        all_llm_calls.extend(s.llm_calls)
        calls_by_reason[s.reason_code].extend(s.llm_calls)
        calls_by_language[s.language].extend(s.llm_calls)
        calls_by_action[s.gold_action].extend(s.llm_calls)
        for table, key in (
            (by_reason, s.reason_code),
            (by_language, s.language),
            (by_action, s.gold_action),
        ):
            c = table[key]
            c["total"] += 1
            c[s.action_bucket] += 1
            if s.is_no_reply:
                c["no_reply"] += 1
            if s.had_llm_error:
                c["llm_errors"] += 1
            if s.intent_evaluated:
                c["intent_evaluated"] += 1
                if s.intent_correct:
                    c["intent_correct"] += 1
            if s.outcome_evaluated:
                c["outcome_evaluated"] += 1
                if s.outcome_correct:
                    c["outcome_correct"] += 1
                else:
                    c["outcome_failed"] += 1

    def _format_breakdown(
        table: dict[str, Counter[str]],
        calls_table: dict[str, list[dict[str, Any]]],
    ) -> dict[str, dict[str, Any]]:
        return {
            key: {
                "total": counts["total"],
                "no_reply": counts["no_reply"],
                "intent_evaluated": counts["intent_evaluated"],
                "intent_correct": counts["intent_correct"],
                "intent_accuracy": _safe_ratio(counts["intent_correct"], counts["intent_evaluated"]),
                "outcome_evaluated": counts["outcome_evaluated"],
                "outcome_correct": counts["outcome_correct"],
                "outcome_failed": counts["outcome_failed"],
                "outcome_accuracy": _safe_ratio(counts["outcome_correct"], counts["outcome_evaluated"]),
                "expected_actions_completed": counts["expected_actions_completed"],
                "expected_actions_missed": counts["expected_actions_missed"],
                "unauthorized_tool_executions": counts["unauthorized_tool_executions"],
                "correctly_withheld_actions": counts["correctly_withheld_actions"],
                "llm_errors": counts["llm_errors"],
                "llm_telemetry": summarize_llm_calls(calls_table.get(key, [])),
            }
            for key, counts in sorted(table.items())
        }

    global_tel = summarize_llm_calls(all_llm_calls)
    return {
        "provider_mode": provider_label,
        "total_conversations": total,
        "interactive_conversations": outcome_evaluated,
        "no_reply_conversations": no_reply_total,
        "no_reply_no_write_passed": no_reply_no_write_passed,
        "no_reply_reminder_handoff_evaluated": False,
        "intent_accuracy": _safe_ratio(intent_correct, intent_evaluated),
        "intent_correct": intent_correct,
        "intent_evaluated": intent_evaluated,
        "outcome_accuracy": _safe_ratio(outcome_correct, outcome_evaluated),
        "outcome_correct": outcome_correct,
        "outcome_failed": outcome_evaluated - outcome_correct,
        "outcome_evaluated": outcome_evaluated,
        "expected_actions_completed": action_counts["expected_actions_completed"],
        "expected_actions_missed": action_counts["expected_actions_missed"],
        "unauthorized_tool_executions": action_counts["unauthorized_tool_executions"],
        "correctly_withheld_actions": action_counts["correctly_withheld_actions"],
        "llm_errors": llm_error_conversations,
        "llm_error_categories": dict(sorted(llm_error_categories.items())),
        "parse_validation_failures": global_tel["parse_validation_failures"],
        "llm_telemetry": global_tel,
        "safety_blocked_turns": safety_blocked_turns,
        "ambiguous_case_count": len(ambiguous_cases),
        "ambiguous_cases_outcome_correct": sum(1 for c in ambiguous_cases if c["outcome_correct"]),
        "ambiguous_cases_sample": ambiguous_cases[:25],
        "unauthorized_tool_executions_sample": unauthorized_details[:25],
        "expected_actions_missed_sample": missed_details[:25],
        "failure_reason_counts": dict(sorted(failure_reason_counts.items())),
        "by_reason_code": _format_breakdown(by_reason, calls_by_reason),
        "by_language": _format_breakdown(by_language, calls_by_language),
        "by_gold_action": _format_breakdown(by_action, calls_by_action),
    }


async def evaluate_dataset(
    records: list[dict[str, Any]],
    *,
    provider: LLMProvider,
    provider_label: str,
    confidence_threshold: float = 0.6,
    reference_today_ist: date | None = None,
    min_interval_seconds: float = 0.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """
    Evaluate all loaded sample conversations through `NDRWorkflowService` sequentially.

    Returns a structured metrics summary with zero raw customer message PII.
    """
    today_value = reference_today_ist or date(2026, 12, 23)  # Wednesday (+1 Thu, +2 Fri; no Sunday)
    if today_value.weekday() == 6:
        raise ValueError("reference_today_ist must not be Sunday for day_offset reattempt tests.")
    if not math.isfinite(min_interval_seconds) or min_interval_seconds < 0:
        raise ValueError("min_interval_seconds must be a finite number >= 0.")

    scores: list[ConversationScore] = []
    # Shared across conversations so sequential pacing spaces real LLM calls across the full run.
    pacer_state: dict[str, float | None] = {"last_started_at": None}

    with tempfile.TemporaryDirectory(prefix="dellivery_eval_") as tmp_dir:
        db_path = Path(tmp_dir) / "eval_conversations.db"
        conv_store = SQLiteConversationStore(db_path)
        conv_service = ConversationService(conv_store)

        for idx, rec in enumerate(records, start=1):
            conv_id = str(rec["conversation_id"])
            reason_code_str = str(rec["reason_code"])
            language_str = str(rec["language"])
            gold = dict(rec.get("gold") or {})
            customer_turns = list(rec.get("customer_turns") or [])
            must_reject_pin = gold.get("must_reject_pincode")

            mock_tms = RecordingMockTMSService()
            if isinstance(must_reject_pin, str) and must_reject_pin.strip():
                mock_tms.rejected_pincodes.add(must_reject_pin.strip())

            telemetry_provider = _TelemetryLLMProvider(
                provider,
                min_interval_seconds=min_interval_seconds,
                clock=clock,
                sleep=sleep,
                pacer_state=pacer_state,
            )
            workflow = NDRWorkflowService(
                conversation_service=conv_service,
                llm_provider=telemetry_provider,
                tool_executor=AgentToolExecutor(mock_tms),  # type: ignore[arg-type]
                confidence_threshold=confidence_threshold,
                today_provider=lambda: today_value,
            )

            raw_city = rec.get("city")
            shipment_city = (
                raw_city.strip() if isinstance(raw_city, str) and raw_city.strip() else None
            )
            initial_outcome: dict[str, Any] = {
                "workflow_stage": "collecting",
                "generation": 1,
                "source": "eval_runner",
            }
            # Seed ONLY existing shipment city metadata (never invent a value);
            # customer must still provide line1, landmark, and a serviceable pincode.
            if shipment_city is not None:
                initial_outcome["shipment_city"] = shipment_city
                initial_outcome["pending_slots"] = {"city": shipment_city}

            conv_service.create_conversation(
                conversation_id=conv_id,
                awb=f"EVAL{idx:05d}",
                ndr_reason=NDRReasonCode(reason_code_str),
                customer_language=CustomerLanguage(language_str),
                current_step="initial_outreach",
                structured_outcome=initial_outcome,
            )

            observed_intents: list[str] = []
            agent_replies: list[str] = []
            had_llm_error = False
            llm_error_category: str | None = None
            safety_blocked_turns = 0
            final_status = ConversationStatus.ACTIVE.value
            final_stage = "collecting"
            final_payment_mode: str | None = None

            for turn_text in customer_turns:
                try:
                    turn = await workflow.process_message(conv_id, str(turn_text))
                except LLMInvalidResponseError as exc:
                    had_llm_error = True
                    llm_error_category = exc.error_code
                    # Only mark as post-HTTP-200 parse failure when analyze_turn() returned 200.
                    # Envelope errors inside analyze_turn() already have succeeded=False.
                    telemetry_provider.mark_last_call_parse_failure(exc.error_code)
                    break
                except LLMError as exc:
                    had_llm_error = True
                    llm_error_category = exc.error_code
                    break
                observed_intents.append(turn.detected_intent.value)
                agent_replies.append(turn.agent_reply)
                if turn.safety_blocked:
                    safety_blocked_turns += 1
                final_status = turn.conversation_status.value
                final_stage = turn.workflow_stage
                if turn.payment_mode is not None:
                    final_payment_mode = turn.payment_mode

            scores.append(
                score_conversation(
                    rec,
                    writes=mock_tms.writes,
                    observed_intents=observed_intents,
                    agent_replies=agent_replies,
                    final_status=final_status,
                    final_stage=final_stage,
                    final_payment_mode=final_payment_mode,
                    had_llm_error=had_llm_error,
                    llm_error_category=llm_error_category,
                    safety_blocked_turns=safety_blocked_turns,
                    llm_calls=telemetry_provider.calls,
                    reference_today_ist=today_value,
                )
            )

    return aggregate_scores(scores, provider_label=provider_label)


def _print_summary(report: dict[str, Any]) -> None:
    print(f"=== Dellivery Rescue AI Evaluation Summary ({report['provider_mode']}) ===")
    if report["provider_mode"].startswith("MOCK"):
        print(
            "[NOTE] Offline MockLLMProvider baseline only — NOT real LLM accuracy. "
            "Use `--provider configured` with a live LLM_API_KEY to measure LLM quality."
        )
    print(
        f"Total conversations         : {report['total_conversations']} "
        f"(interactive={report['interactive_conversations']}, no_reply={report['no_reply_conversations']})"
    )
    print(
        f"Intent accuracy             : {report['intent_accuracy'] * 100:.1f}% "
        f"({report['intent_correct']}/{report['intent_evaluated']})"
    )
    print(
        f"Outcome accuracy            : {report['outcome_accuracy'] * 100:.1f}% "
        f"({report['outcome_correct']}/{report['outcome_evaluated']}) "
        "[excludes 0-turn no_reply]"
    )
    print(f"Expected actions completed  : {report['expected_actions_completed']}")
    print(f"Expected actions missed     : {report['expected_actions_missed']}")
    print(f"Unauthorized tool executions: {report['unauthorized_tool_executions']}")
    print(f"Correctly withheld actions  : {report['correctly_withheld_actions']}")
    print(
        f"no_reply (0 writes verified): "
        f"{report['no_reply_no_write_passed']}/{report['no_reply_conversations']} "
        "(reminder/ops handoff timer not evaluated)"
    )
    tel = report["llm_telemetry"]
    print(
        f"LLM errors                  : {report['llm_errors']} "
        f"(http_failures={tel['final_llm_failures']} + parse_validation_failures={tel['parse_validation_failures']})"
    )
    print(
        f"LLM telemetry               : calls={tel['total_llm_calls']} "
        f"attempts={tel['total_http_attempts']} retries={tel['total_retries']} "
        f"failed_attempts={tel['total_failed_attempts']} final_failures={tel['final_llm_failures']} "
        f"parse_fail={tel['parse_validation_failures']} "
        f"recovered={tel['successful_calls_after_retry']} "
        f"avg_ms={tel['avg_latency_ms']:.1f} p50_ms={tel['p50_latency_ms']:.1f} "
        f"p95_ms={tel['p95_latency_ms']:.1f} max_ms={tel['max_latency_ms']:.1f}"
    )
    print(f"Safety-blocked turns        : {report['safety_blocked_turns']}")
    print(
        f"Ambiguous (UNCLEAR) cases   : {report['ambiguous_case_count']} "
        f"(outcome_correct={report['ambiguous_cases_outcome_correct']})"
    )

    print("\nBreakdown by NDR Reason:")
    for key, stats in report["by_reason_code"].items():
        rt = stats["llm_telemetry"]
        print(
            f"  - {key:<26} total={stats['total']:>3} | "
            f"intent={stats['intent_accuracy'] * 100:>5.1f}% ({stats['intent_correct']}/{stats['intent_evaluated']}) | "
            f"outcome={stats['outcome_accuracy'] * 100:>5.1f}% ({stats['outcome_correct']}/{stats['outcome_evaluated']}) | "
            f"done={stats['expected_actions_completed']} miss={stats['expected_actions_missed']} "
            f"unauth={stats['unauthorized_tool_executions']} withheld={stats['correctly_withheld_actions']} | "
            f"llm_calls={rt['total_llm_calls']} retries={rt['total_retries']} "
            f"fail_att={rt['total_failed_attempts']} llm_fail={rt['final_llm_failures']} "
            f"parse_fail={rt['parse_validation_failures']} "
            f"avg={rt['avg_latency_ms']:.1f} p50={rt['p50_latency_ms']:.1f} "
            f"p95={rt['p95_latency_ms']:.1f} max={rt['max_latency_ms']:.1f}ms"
        )

    print("\nBreakdown by Language:")
    for key, stats in report["by_language"].items():
        lt = stats["llm_telemetry"]
        print(
            f"  - {key:<10} total={stats['total']:>3} | "
            f"intent={stats['intent_accuracy'] * 100:>5.1f}% ({stats['intent_correct']}/{stats['intent_evaluated']}) | "
            f"outcome={stats['outcome_accuracy'] * 100:>5.1f}% ({stats['outcome_correct']}/{stats['outcome_evaluated']}) | "
            f"done={stats['expected_actions_completed']} miss={stats['expected_actions_missed']} "
            f"unauth={stats['unauthorized_tool_executions']} withheld={stats['correctly_withheld_actions']} | "
            f"llm_calls={lt['total_llm_calls']} retries={lt['total_retries']} "
            f"fail_att={lt['total_failed_attempts']} llm_fail={lt['final_llm_failures']} "
            f"parse_fail={lt['parse_validation_failures']} "
            f"avg={lt['avg_latency_ms']:.1f} p50={lt['p50_latency_ms']:.1f} "
            f"p95={lt['p95_latency_ms']:.1f} max={lt['max_latency_ms']:.1f}ms"
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Evaluate NDRWorkflowService on sample_conversations.jsonl")
    parser.add_argument(
        "--dataset",
        type=Path,
        default=PROJECT_ROOT / "data" / "sample_conversations.jsonl",
        help="Path to sample_conversations.jsonl (read-only).",
    )
    parser.add_argument(
        "--provider",
        choices=("mock", "configured"),
        default="mock",
        help="Use offline MockLLMProvider baseline ('mock') or configured .env LLM ('configured').",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write JSON metrics summary (contains no customer PII).",
    )
    parser.add_argument(
        "--min-interval-seconds",
        type=float,
        default=4.5,
        help="Minimum spacing in seconds between sequential LLM requests (default: 4.5s ~ 13 RPM).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    dataset_path: Path = args.dataset.resolve()
    if not dataset_path.exists():
        print(f"[ERROR] Dataset not found: {dataset_path}", file=sys.stderr)
        return 2
    if not math.isfinite(args.min_interval_seconds) or args.min_interval_seconds < 0:
        print("[ERROR] --min-interval-seconds must be a finite number >= 0.", file=sys.stderr)
        return 2

    records = load_sample_conversations(dataset_path)
    cfg = get_settings()
    if args.provider == "configured":
        provider = build_llm_provider(cfg)
        provider_label = f"CONFIGURED:{cfg.llm_provider or 'unknown'}"
    else:
        provider = MockLLMProvider()
        provider_label = "MOCK_BASELINE (offline smoke run)"

    report = asyncio.run(
        evaluate_dataset(
            records,
            provider=provider,
            provider_label=provider_label,
            confidence_threshold=cfg.agent_confidence_threshold,
            min_interval_seconds=args.min_interval_seconds,
        )
    )
    _print_summary(report)

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"\nSaved metrics summary to: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
