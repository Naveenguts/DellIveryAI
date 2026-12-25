# Dellivery Rescue AI — System Architecture

This document describes the **implemented** architecture of Dellivery Rescue AI based strictly on the current repository source code. It covers dual PostgreSQL/SQLite persistence, Bearer-token RBAC, conversation-scoped customer session tokens, inbound rate limiting, and restricted CORS. Unimplemented infrastructure (such as Redis, Kubernetes, or payment webhooks) is intentionally omitted.

---

## 1. High-Level System Architecture

![Dellivery Rescue AI System Architecture](diagrams/system-architecture.png)

```mermaid
flowchart TB
    %% Visual styling by flow category
    classDef external fill:#FEF3C7,stroke:#D97706,stroke-width:1.5px,color:#78350F
    classDef frontend fill:#DBEAFE,stroke:#2563EB,stroke-width:1.5px,color:#1E3A8A
    classDef backend fill:#F1F5F9,stroke:#475569,stroke-width:1.5px,color:#0F172A
    classDef ai fill:#EDE9FE,stroke:#7C3AED,stroke-width:1.5px,color:#4C1D95
    classDef storage fill:#DCFCE7,stroke:#16A34A,stroke-width:1.5px,color:#14532D
    classDef safety fill:#FFE4E6,stroke:#E11D48,stroke-width:1.5px,color:#881337

    Customer["Customer (API Client / Chat Caller)"]:::external
    Operator["Operations User (Browser)"]:::external

    subgraph FE["Frontend — React + Vite + JavaScript (frontend/)"]
        DashUI["DashboardPage (KPIs & Breakdowns)"]:::frontend
        NdrUI["NdrManagementPage (Search, Filters, Pagination)"]:::frontend
        ShipUI["ShipmentDetailPage (Sanitized Shipment & Ops)"]:::frontend
        ConvUI["ConversationsPage (Thread List)"]:::frontend
        ConvDetailUI["ConversationDetailPage (Timeline & TakeoverPanel)"]:::frontend
        OpsClient["opsClient.js (Fetch API, Conditional Content-Type)"]:::frontend
    end

    subgraph BE["Backend — FastAPI Application (app/)"]
        direction TB
        subgraph Routers["API Routers (app/routers/)"]
            ConvAPI["conversations.py (/api/v1/conversations/*)"]:::backend
            EvalAPI["eval.py (/api/eval/*)"]:::backend
            OpsAPI["ops.py (/api/v1/ops/*)"]:::backend
            DevNdrAPI["ndr.py (/api/v1/dev/ndrs/* — Local Only)"]:::backend
            HealthAPI["health.py (/health)"]:::backend
        end

        subgraph Services["Core Services (app/services/)"]
            Workflow["NDRWorkflowService (State Machine & Lease Heartbeat)"]:::backend
            ConvSvc["ConversationService (Validation & Message Ops)"]:::backend
            EvalSvc["EvalService & EvalSessionKeyStore (In-Memory Keys)"]:::backend
            OpsSvc["OpsService (KPIs, Timeline, Filtering)"]:::backend
            OpsCtrl["OpsControlService (Escalate, Takeover, Reply, Release)"]:::backend
            DevNdrSvc["NDRDatasetStore (Local JSONL Reader)"]:::backend
            Safety["Response Safety & Deterministic Gates (STOP, Confirmation, Pincode Fail-Closed)"]:::safety
            Tools["AgentToolExecutor (5 Allowed Tools Only)"]:::safety
            TMSSvc["TMSService (Business Validation & Deadline Enforcement)"]:::backend
            TMSClient["DelliveryTMSClient (HTTPX, 30 req/min Limiter, Retries, Retry-After, Idempotency-Key)"]:::backend
        end
    end

    subgraph AI["AI & Safety Layer (app/services/)"]
        PIIGuard["pii_guard.py (Phone/Email Masking & Prompt-Injection Check)"]:::safety
        LLMProv["llm_provider.py (OpenAI-Compatible / MockLLMProvider, Bounded Retry)"]:::ai
        Schema["AgentLLMOutput (Strict Pydantic Schema, extra=forbid)"]:::ai
    end

    subgraph DB["Persistence & Local Cache"]
        ConvDB[("PostgreSQL (DATABASE_URL) or conversations.db (SQLite WAL)")]:::storage
        OpsDB[("PostgreSQL (DATABASE_URL) or tms_operations.db (SQLite WAL)")]:::storage
        SnapshotCache[("OpsMetricsSnapshotStore & OpsTTLCache (In-Memory, Tenant-Hashed)")]:::storage
        LocalJSONL[("data/ndr_events.jsonl (Dev Analysis Only)")]:::storage
    end

    subgraph SEC["Security Middleware & Auth (app/core/)"]
        CORS["CORS (Configured Origins, GET/POST/OPTIONS, Explicit Headers)"]:::safety
        RL["InboundRateLimiter (Per-IP Sliding Window, Anti-Spoof XFF)"]:::safety
        RBAC["Bearer-Token RBAC (viewer / operator / admin, Fail-Closed Prod)"]:::safety
        CustTok["Customer Session Bootstrap & HMAC Scoped Token"]:::safety
    end

    subgraph EXT["External Integrations"]
        TMSAPI["Dellivery TMS REST API (NDRs, Shipments, Pincodes, 5 Writes)"]:::external
        LLMAPI["Gemini OpenAI-Compatible LLM API"]:::external
    end

    %% Frontend internal & API calls
    Operator --> DashUI & NdrUI & ShipUI & ConvUI & ConvDetailUI
    DashUI & NdrUI & ShipUI & ConvUI & ConvDetailUI --> OpsClient
    OpsClient -->|"GET /metrics, /ndrs, /shipments, /conversations, /timeline"| OpsAPI
    OpsClient -->|"POST escalate, takeover, reply, release"| OpsAPI
    OpsClient -->|"GET /health"| HealthAPI

    %% Flow A: NDR ingestion (non-blocking background refresh)
    OpsAPI -->|"metrics & ndrs (shared single-flight refresh)"| OpsSvc
    OpsAPI -->|"conversations (SQLite-only dependency)"| OpsSvc
    OpsSvc <-->|"read / commit complete snapshot"| SnapshotCache
    OpsSvc -->|"background scan / shipment GET"| TMSSvc
    DevNdrAPI --> DevNdrSvc --> LocalJSONL

    %% Flow B: Customer resolution
    Customer -->|"POST /messages (optional client_message_id)"| ConvAPI
    Customer -.->|"POST /api/eval/*"| EvalAPI
    EvalAPI --> EvalSvc --> Workflow
    ConvAPI --> Workflow
    Workflow <-->|"pre-LLM pending persist, intent update, lease"| ConvSvc
    ConvSvc <-->|"BEGIN IMMEDIATE"| ConvDB
    Workflow --> Safety
    Workflow -->|"pre-insert history + redacted context"| PIIGuard
    PIIGuard -->|"masked prompt"| LLMProv
    LLMProv -.->|"HTTPS Chat Completions"| LLMAPI
    LLMProv -->|"JSON output"| Schema
    Schema -->|"untrusted intent & slots"| Workflow

    %% Flow C: Confirmed TMS action
    Safety -->|"only after explicit confirmation or STOP"| Tools
    Tools --> TMSSvc
    TMSSvc <-->|"claim pending / mark succeeded / uncertain"| OpsDB
    TMSSvc --> TMSClient
    TMSClient -.->|"GET /v1/ndr, /shipments, /pincodes; POST 5 writes"| TMSAPI

    %% Flow D: Human takeover (blocks AI & TMS writes)
    OpsAPI --> OpsCtrl
    OpsCtrl <-->|"mutate_conversation (human_takeover flag, operator msg)"| ConvDB
    OpsSvc -->|"merged timeline"| ConvDB & OpsDB
    OpsCtrl -.->|"sets human_takeover=true (pauses AI, LLM & TMS writes)"| Workflow
```

### Flow Summary

| Flow | Path in Implementation |
|---|---|
| **A. NDR Ingestion & Dashboard** | `Dellivery TMS` → `DelliveryTMSClient` → `TMSService` → `OpsService` background single-flight refresh → `OpsMetricsSnapshotStore` / `OpsTTLCache` → `/api/v1/ops/metrics` & `/api/v1/ops/ndrs` → `DashboardPage` / `NdrManagementPage`. |
| **B. Customer Resolution** | `Customer` → `/api/v1/conversations/{id}/messages` → `NDRWorkflowService` (persists `pending` message via `ConversationService`) → `pii_guard` → `LLMProvider` → `AgentLLMOutput` → deterministic validation → `response_safety` → persisted reply. |
| **C. Confirmed TMS Action** | Explicit customer confirmation → `NDRWorkflowService` → `AgentToolExecutor` → `TMSService` → `SQLiteIdempotencyStore` (`pending` + `owner_id` lease) → `DelliveryTMSClient` → `Dellivery TMS` → persisted status (`succeeded` / `pending` uncertain) → `Conversation Timeline`. |
| **D. Human Takeover** | `TakeoverPanel` → `/api/v1/ops/conversations/{id}/{escalate,takeover,reply,release}` → `OpsControlService` → `conversations.db` (`human_takeover=true`, `sender="operator"`) → `TimelineView`. During takeover, `NDRWorkflowService` saves incoming customer messages but **skips LLM calls, AI replies, and automatic TMS writes** (except `STOP` opt-out). |
| **E. Safety Controls** | `STOP` opt-out checked before takeover and LLM; `pii_guard` masks phone/email and flags prompt injection before LLM; `TMSService` fails closed on pincode validation (`valid is True and serviceable is True`); `DelliveryTMSClient` enforces 30 req/min rate limit, capped `Retry-After`, and exponential backoff; `response_safety` blocks unsupported refund/discount/payment promises. |

---

## 2. Customer Reattempt Sequence Diagram

![Customer Reattempt Sequence Diagram](diagrams/reattempt-sequence.jpg)

```mermaid
sequenceDiagram
    autonumber
    actor Customer
    participant API as FastAPI (conversations.py)
    participant WF as NDRWorkflowService
    participant DB as SQLite (conversations.db)
    participant PII as pii_guard.py
    participant LLM as LLMProvider (Gemini-Compat)
    participant Tool as AgentToolExecutor / TMSService
    participant Idem as SQLite (tms_operations.db)
    participant TMS as Dellivery TMS API

    Customer->>API: POST /api/v1/conversations/{id}/messages {"text": "Tomorrow afternoon", "client_message_id": "msg-1"}
    API->>WF: process_message(id, text, client_message_id)
    WF->>DB: claim_processing("ai", owner_id, lease=135s) + start heartbeat
    WF->>DB: load prior history (pre-insert)
    WF->>DB: get_or_create_customer_message_for_processing (status="pending")
    WF->>PII: build_safe_llm_context(history, text)
    PII-->>WF: PII-masked minimal context
    WF->>LLM: analyze_turn(SYSTEM_PROMPT, safe_context)
    alt LLM returns HTTP 429 / Timeout / Invalid JSON
        LLM-->>WF: Raises LLMError (502 / 504)
        WF->>DB: release_processing("ai", owner_id) (message stays "pending", state unchanged)
        WF-->>API: HTTP 502 / 504 (safe retry possible with same client_message_id & text)
    else LLM succeeds with valid AgentLLMOutput
        LLM-->>WF: FUTURE_DELIVERY_REQUESTED {day: "tomorrow", slot: "afternoon"}
        WF->>WF: validate_reattempt_date (today..+3d IST, no Sunday) & slot
        WF->>DB: update_message_intent(msg_id, "FUTURE_DELIVERY_REQUESTED", status="completed")
        WF->>DB: add_agent_message("Please confirm... Reply 'Yes, correct'")
        WF->>DB: update_conversation_status(stage="awaiting_confirmation", pending_slots, pending_operation_id)
        WF->>DB: release_processing("ai", owner_id)
        API-->>Customer: 200 OK (asks explicit confirmation; 0 TMS writes)
    end

    Customer->>API: POST /api/v1/conversations/{id}/messages {"text": "Yes, correct"}
    API->>WF: process_message(id, "Yes, correct")
    WF->>DB: claim_processing("ai", owner_id)
    WF->>WF: stage == "awaiting_confirmation" & is_explicit_confirmation() == True (no LLM call)
    WF->>Tool: schedule_reattempt(awb, date, slot, note, operation_id)
    Tool->>Idem: BEGIN IMMEDIATE: claim operation (status="pending", idempotency_key, owner_id)
    Tool->>TMS: POST /v1/shipments/{awb}/reattempt + Idempotency-Key
    alt TMS confirms 200 OK
        TMS-->>Tool: 200 OK
        Tool->>Idem: mark_succeeded (WHERE operation_id=? AND owner_id=?)
        WF->>DB: save customer/agent messages + stage="completed", status="resolved"
        API-->>Customer: 200 OK (confirmed; action_result.status="succeeded")
    else TMS times out / 429 / 5xx
        TMS-->>Tool: Uncertain error
        Tool->>Idem: keep status="pending" (never assume failure or rotate key)
        WF->>DB: stage="executing_uncertain" (blocks duplicate writes)
        API-->>Customer: 200 OK (pending verification; no duplicate POST)
    end
    WF->>DB: release_processing("ai", owner_id)
```

---

## 3. Component Responsibilities

| Layer | Component | Responsibility |
|---|---|---|
| **Frontend** | `DashboardPage.jsx` | Displays live KPIs (`Total NDRs`, `Rescued`, `RTO Confirmed`, `Pending Chats`, `Rescue Rate`), reason/brand breakdowns, metric definitions, and polling/stale indicators without showing fake zeros. |
| **Frontend** | `NdrManagementPage.jsx` | Paginated live NDR table with non-PII search (AWB, brand, reason, city), reason/shipment/chat filters, and stale-while-refreshing polling. |
| **Frontend** | `ShipmentDetailPage.jsx` | Shows sanitized live shipment state, indicators, TMS timeline, linked conversation summary, and secret-free TMS operation records. |
| **Frontend** | `ConversationsPage.jsx` / `ConversationDetailPage.jsx` | Lists persisted threads (lightweight SQLite-only API) and renders the unified chronological timeline alongside `TakeoverPanel.jsx`. |
| **Frontend** | `opsClient.js` | Centralized Fetch wrapper; adds `Content-Type: application/json` only when a request body is present so `GET` requests avoid unnecessary CORS preflights. |
| **Backend** | `app/core/auth.py` & `app/core/rate_limit.py` | Constant-time Bearer-token RBAC (`viewer`/`operator`/`admin`), fail-closed production enforcement (`503` without `OPS_API_KEYS`), HMAC-SHA256 conversation-scoped `X-Customer-Session-Token` issuance/verification, and per-IP sliding-window rate limiting (`TRUST_PROXY_HEADERS=true` reads rightmost `X-Forwarded-For`). |
| **Backend** | `app/core/database.py` & PostgreSQL stores | Lazy `psycopg_pool.ConnectionPool` (`postgres://` normalized to `postgresql://`, `SET search_path` committed in configure hook), `PostgresConversationStore` and `PostgresIdempotencyStore` using `SELECT ... FOR UPDATE`, automatically selected when `DATABASE_URL` is configured (SQLite preserved when unset). |
| **Backend** | `app/routers/*` | Thin HTTP layer for `/health`, `/api/v1/dev/ndrs`, `/api/v1/conversations` (including `/customer-sessions` bootstrap, `10 req/min`), `/api/eval`, and `/api/v1/ops` (including `/me` and `/demo-status`). |
| **Backend** | `NDRWorkflowService` | Deterministic Python state machine for all 5 NDR reasons, explicit confirmation, `STOP` opt-out, takeover pause, pre-LLM persistence, and heartbeat-renewed AI turn locking. |
| **Backend** | `ConversationService` & `SQLiteConversationStore` | Input validation, WAL SQLite persistence, legacy schema migrations, `client_message_id` uniqueness & payload-mismatch check, and owner-fenced processing leases. |
| **Backend** | `OpsService` & `OpsControlService` | Live KPI calculation (`PREPAID_PENDING` excluded from rescues), single-flight background snapshot refresh, timeline merging, and human escalation/takeover/reply/release. |
| **Backend** | `AgentToolExecutor` & `TMSService` | Exposes exactly 5 write tools (`schedule_reattempt`, `update_address`, `switch_to_prepaid`, `confirm_rto`, `opt_out`), enforces pincode fail-closed checks, operation deadlines, and SQLite idempotency. |
| **Backend** | `DelliveryTMSClient` | Async HTTPX client handling Bearer auth, `next_page` pagination, 30 req/min sliding-window rate limiting, capped `Retry-After`, exponential backoff, and `Idempotency-Key` reuse. |
| **AI & Safety** | `pii_guard.py` / `llm_provider.py` / `response_safety.py` | Masks phone/email before LLM calls, detects prompt injection, performs bounded LLM retries with hard deadline, validates strict `AgentLLMOutput` JSON, and blocks unsupported promises. |

---

## 4. Key Architectural Design Decisions

1. **LLM vs. Deterministic Business Logic**
   - The LLM is treated strictly as an **untrusted proposal generator** for intent, language, confidence, and slot extraction.
   - Python owns all validation, confirmation gates, tool authorization, state transitions, and TMS writes. `AgentLLMOutput` uses `extra="forbid"` so unexpected keys cannot trigger actions.

2. **Explicit Customer Confirmation**
   - No reattempt, address update, COD-to-prepaid switch, or RTO confirmation is executed until the customer explicitly confirms (`is_explicit_confirmation()`). Rejections reset pending slots safely without issuing a TMS write.

3. **Idempotent TMS Writes (Cross-Process Safe)**
   - Operations are persisted as `pending` in `data/tms_operations.db` **before** calling TMS, keyed with a SHA-256 `payload_hash` and stable `Idempotency-Key`.
   - `BEGIN IMMEDIATE`, owner-fenced updates (`WHERE operation_id = ? AND owner_id = ?`), and an operation deadline (`45s`) strictly shorter than the SQLite lease (`90s`) prevent duplicate concurrent executions across processes.
   - Uncertain outcomes (`timeout`, `429`, `5xx`, connection drop, invalid JSON) remain `pending` (`executing_uncertain`) rather than assuming failure.

4. **Human Takeover & Operator RBAC**
   - Takeover uses `human_takeover=true` in `structured_outcome` under atomic row-locked mutations (`SELECT ... FOR UPDATE` in PostgreSQL, `BEGIN IMMEDIATE` in SQLite).
   - While active, AI replies, LLM calls, and automatic TMS writes are paused; customer messages continue saving so operators see them; `STOP` opt-out remains active; releasing clears takeover without executing any pending writes.
   - All `/api/v1/ops/*` endpoints work publicly without login when `OPS_AUTH_ENABLED=false` (default showcase mode for `https://dell-ivery-ai-one.vercel.app/`), while rate limiting, CORS, PII masking, confirmation gates, and `STOP` opt-out remain active. Setting `OPS_AUTH_ENABLED=true` with `OPS_API_KEYS` enables strict fail-closed Bearer-token RBAC (`viewer`+ reads, `operator`+ mutations, `operator_id` derived strictly from the token).

5. **Customer Session Bootstrap & Token Isolation**
   - Customer browsers call `POST /api/v1/conversations/customer-sessions` (`10 req/min` per IP), which always creates a server-generated UUID and returns a short-lived HMAC-SHA256 `X-Customer-Session-Token` scoped to that conversation ID.
   - `POST /api/v1/conversations/{id}/messages` verifies either that scoped token (403 on cross-conversation reuse, 401 if expired/tampered) or an `operator`/`admin` Bearer token. Customer browsers never receive operator credentials or `CUSTOMER_SESSION_SECRET`.

6. **Inbound Rate Limiting & CORS**
   - `app/main.py` enforces restricted CORS (`GET`, `POST`, `OPTIONS`; headers `Authorization`, `Content-Type`, `X-Request-ID`, `X-Customer-Session-Token`; exposed `X-Request-ID`, `X-Customer-Session-Token`) and disables `/docs`, `/redoc`, and `/openapi.json` automatically in `APP_ENV=production`.
   - `InboundRateLimiter` ignores `X-Forwarded-For` by default and uses only the rightmost proxy-appended entry when `TRUST_PROXY_HEADERS=true`.

7. **PII Protection**
   - Phone numbers and emails are masked before leaving the backend for the LLM; unnecessary AWB, name, phone, and stored address fields are omitted from prompts.
   - Ops API responses and logs strip raw phone numbers, names, street addresses, API keys, and raw idempotency keys.
   - Phone-number-like `client_message_id` values are rejected with HTTP `422`.

8. **Background Metrics & NDR Snapshot Refresh**
   - The live TMS sandbox contains ~2,003 NDR records (~41 pages at `per_page=50`) behind a `30 req/min` rate limit.
   - Both `GET /api/v1/ops/metrics` and `GET /api/v1/ops/ndrs` share one tenant-isolated `OpsMetricsSnapshotStore` (`OPS_SNAPSHOT_TTL_SECONDS=180s`) with single-flight background refreshes. Cold calls return immediately (`metrics_available=false` / `data_available=false`, `refreshing=true`), and warm/stale snapshots serve immediately in tens of milliseconds without blocking or exposing fake zeros.
   - `GET /api/v1/ops/conversations` uses a separate lightweight DB-only dependency (`get_ops_conversations_service`) so local reads never initialize `DelliveryTMSClient` or TLS certificates.

---

## 5. Details Not Verified / Not Present in Repository

- **No payment-completion webhook:** `PREPAID_PENDING` transitions to `PREPAID` externally in the TMS; no callback endpoint exists in this repo.
- **Per-worker in-memory rate limiter & snapshot cache:** If scaled across multiple Uvicorn workers or containers, counters and metric snapshots are local to each worker (no Redis configured).
- **No automated browser E2E runner:** Playwright/Vitest are not installed; frontend architecture was verified from source code, `vite build`, and live API probes.
