# Dellivery Rescue AI

An AI-powered, human-supervised Non-Delivery Report (NDR) resolution platform built for the **India AI Open Challenge — Forward Deployed Engineer (Build)**.

Dellivery Rescue AI helps logistics operations teams reduce Cash-on-Delivery (COD) delivery failures and Return to Origin (RTO) losses by conversing with customers across supported languages, collecting and validating delivery details, obtaining explicit customer confirmation, executing safe idempotent updates against the Dellivery TMS, and supporting human operator takeover through a React operations console.

---

## Public Hackathon Evaluation (No Login Required)

- **Live Frontend URL:** https://dell-ivery-ai-one.vercel.app/
- **Access:** Open the URL directly — **no login, operator ID, or Bearer token is required** to explore the evaluation console.
- **Evaluator Walkthrough:**
  1. **Operations Dashboard (`/`):** View live sanitized NDR KPIs, rescue rate, and reason/brand breakdowns (shows syncing indicator on cold cache, never fake zeros).
  2. **NDR Management (`/ndrs`):** Search by AWB, brand, reason, or city; filter by reason, shipment status, and chat status; paginate across NDR records.
  3. **Shipment Detail (`/shipments/:awb`):** Inspect sanitized shipment state, timeline events, linked conversation, and TMS operation records (zero phone numbers, street addresses, or API keys).
  4. **Conversations (`/conversations` & `/conversations/:id`):** Browse persisted threads and chronological timelines (including human escalation, takeover, operator reply, and release controls).
  5. **Customer Chat Demo (`/demo/chat`):** Use **Simulated Customer Preview** for an instant local walkthrough, or **Live Backend API** to send messages through the real FastAPI workflow and configured Gemini LLM (each session receives its own short-lived, conversation-scoped `X-Customer-Session-Token` via `POST /api/v1/conversations/customer-sessions`).
- **Security Boundaries in Public Evaluation Mode:**
  - All secrets (`TMS_API_KEY`, `LLM_API_KEY`, `DATABASE_URL`, `CUSTOMER_SESSION_SECRET`) stay exclusively on the Render backend.
  - Customer PII is masked/excluded from API responses, logs, and LLM prompts.
  - No unrestricted or destructive TMS write endpoints are exposed; every TMS write requires explicit customer confirmation, backend validation, and persisted idempotency.
  - Official challenge evaluation API (`/api/eval/*`) contracts remain intact.
  - Strict operator RBAC can be enabled anytime via `OPS_AUTH_ENABLED=true` + `OPS_API_KEYS`.

---

## Table of Contents

1. [Problem Statement & Business Impact](#1-problem-statement--business-impact)
2. [Solution & Key Capabilities](#2-solution--key-capabilities)
3. [Implementation Status](#3-implementation-status)
4. [Features](#4-features)
5. [System Architecture](#5-system-architecture)
6. [Technology Stack](#6-technology-stack)
7. [Repository Structure](#7-repository-structure)
8. [Prerequisites](#8-prerequisites)
9. [Installation & Setup (Windows PowerShell)](#9-installation--setup-windows-powershell)
10. [Environment Variable Configuration](#10-environment-variable-configuration)
11. [Running the Backend & Frontend](#11-running-the-backend--frontend)
12. [API Documentation & Key Endpoints](#12-api-documentation--key-endpoints)
13. [Database & Persistence Details](#13-database--persistence-details)
14. [TMS Integration, Retries, Rate Limiting & Idempotency](#14-tms-integration-retries-rate-limiting--idempotency)
15. [AI Workflow Explanation](#15-ai-workflow-explanation)
16. [Human Takeover Workflow](#16-human-takeover-workflow)
17. [Evaluation Methodology & Actual Benchmark Results](#17-evaluation-methodology--actual-benchmark-results)
18. [Safety & Failure Handling](#18-safety--failure-handling)
19. [Known Limitations & Future Improvements](#19-known-limitations--future-improvements)
20. [Demo Walkthrough](#20-demo-walkthrough)
21. [Screenshots](#21-screenshots)

---

## 1. Problem Statement & Business Impact

Delivery attempts for e-commerce shipments—especially Cash-on-Delivery (COD) orders—frequently fail due to:

- Customer unavailability (`CUSTOMER_NOT_REACHABLE`)
- Incorrect or incomplete addresses (`ADDRESS_ISSUE`)
- Cash not ready (`COD_NOT_READY`)
- Customer refusal (`CUSTOMER_REFUSED`)
- Requests for future delivery dates/slots (`FUTURE_DELIVERY_REQUESTED`)

When NDRs are not resolved quickly, shipments convert into Return to Origin (RTO), causing reverse-logistics costs, delayed cash flow, inventory lockup, and poor customer experience. Manual calling teams struggle to reach every shipment promptly across regional languages.

---

## 2. Solution & Key Capabilities

Dellivery Rescue AI pairs an **untrusted LLM intent/slot extractor** with a **deterministic Python state machine**, ensuring that the LLM can understand customer replies in natural language while backend business rules strictly control validation, authorization, explicit confirmation, and TMS writes.

An operations console built with React + Vite allows staff to monitor live TMS NDRs, review KPIs and unified timelines, escalate conversations, take over threads from the AI, send operator replies, and release conversations back to the AI safely.

---

## 3. Implementation Status

| Component | Status | Notes |
|---|---|---|
| FastAPI backend & modular services | Implemented | 243 passing pytest tests (1 pre-existing Starlette warning) |
| Local NDR dataset analysis routes (`/api/v1/dev/ndrs`) | Implemented | Read-only development/analysis routes |
| Dellivery TMS async client & service layer | Implemented | Live read-only verified; controlled sandbox writes verified separately |
| Persistent SQLite TMS write idempotency | Implemented | `BEGIN IMMEDIATE`, owner fencing, operation deadline < lease |
| Persistent SQLite conversations & messages | Implemented | Separate DB, WAL mode, backward-compatible migrations |
| Incoming `client_message_id` idempotency & lease heartbeat | Implemented | Opt-in per conversation; safe retry after LLM failure; payload mismatch check |
| Multilingual intent detection & slot extraction | Implemented | English, Hindi, Hinglish, Tamil via OpenAI-compatible Gemini endpoint |
| Deterministic 5-reason NDR workflow & confirmation | Implemented | Strictly Python-controlled; no unconfirmed writes |
| Official challenge evaluation API (`/api/eval/*`) | Implemented | Per-session TMS API key isolation (in-memory only) |
| Offline 300-conversation evaluation harness | Implemented | `scripts/run_eval.py` (uses mocked TMS) |
| Human escalation, takeover, operator reply & release | Implemented | No production operator authentication yet |
| Operations Read APIs & background snapshot refresh | Implemented | Shared tenant-isolated `OpsMetricsSnapshotStore` (2,003 live NDRs) |
| React + Vite + Tailwind + JavaScript dashboard | Implemented | 5 pages, production build verified |
| Automated headless browser E2E UI tests | Not implemented | Manual browser check pending Chrome remote debugging |
| Operator authentication / RBAC | Planned | Currently uses client-supplied `operator_id` |
| Payment gateway completion webhook (`PREPAID_PENDING` → `PREPAID`) | Planned | TMS only initiates `PREPAID_PENDING` |

---

## 4. Features

- **NDR Management:** Live TMS NDR table with non-PII search (AWB, NDR ID, brand, reason, city, status), filters (NDR reason, shipment status, conversation status), pagination, and non-blocking background refresh.
- **Multilingual AI Customer Conversations:** Supports English (`en`), Hindi (`hi`), Hinglish (`hinglish`), and Tamil (`ta`) with structured JSON outputs validated against Pydantic (`AgentLLMOutput`).
- **Deterministic Workflow & Slot Collection:** Python-controlled state machine for all five NDR reasons (`schedule_reattempt`, `update_address`, `switch_to_prepaid`, `confirm_rto`, `opt_out`).
- **Address & Pincode Validation:** Verifies pincodes through TMS (`GET /v1/pincodes/{pincode}`), failing closed unless `valid === true` and `serviceable === true`. Uses trusted shipment city from TMS as fallback only when the customer does not provide a different city.
- **Explicit Customer Confirmation:** No reattempt, address update, prepaid switch, or RTO write runs until the customer explicitly confirms. Rejections reset pending actions safely without writing to TMS.
- **Idempotent TMS Write-Backs:** Every write persists a `pending` row in SQLite before calling TMS, reuses the exact `Idempotency-Key` across retries, enforces an operation deadline shorter than the SQLite lease, and fences updates with `owner_id`.
- **Human Takeover & Operator Replies:** Operators can escalate, claim takeover, reply directly (stored with `sender="operator"`), and release back to AI. AI replies, LLM calls, and automatic TMS writes pause during takeover, while `STOP` opt-out remains active.
- **STOP Opt-Out:** Recognizes `STOP` and equivalent opt-out phrases across all four supported languages, triggers `opt_out` via TMS, closes the conversation, and blocks further outbound messages.
- **Operations Dashboard & Metrics:** Displays total NDRs, rescued shipments, RTO confirmations, pending conversations, uncertain operations, rescue rate, metric definitions, and breakdowns by reason and brand—explicitly distinguishing `PREPAID_PENDING` from completed payments.
- **Conversation Timeline:** Merges TMS shipment events, customer/agent/operator messages, ops escalation/takeover/release audit events, and TMS write operation statuses chronologically.
- **PII Protection:** Masks phone numbers and emails before sending context to the LLM; excludes unnecessary AWB, name, phone, and stored address fields from LLM prompts; strips raw phone numbers, names, full street addresses, API keys, and idempotency keys from ops API responses and logs; rejects phone-number-like `client_message_id` values.

---

## 5. System Architecture

```text
+----------------------------------+
|   React + Vite + Tailwind UI     |
|  (Dashboard, NDRs, Shipments,    |
|   Conversations, Takeover)       |
+----------------+-----------------+
                 | HTTP / JSON (CORS)
                 v
+----------------------------------+
|       FastAPI Application        |
|  /health                         |
|  /api/v1/ops/*                   |
|  /api/v1/conversations/*         |
|  /api/v1/dev/ndrs/* (local only) |
|  /api/eval/*                     |
+---+------------+-------------+---+
    |            |             |
    v            v             v
+--------+  +---------+  +--------------------+
| Ops    |  | NDR     |  | SQLite Stores      |
| Service|  | Workflow|  | (sqlite3, WAL)     |
| & TTL  |  | Engine  |  | - conversations.db |
| Cache  |  +----+----+  | - tms_operations.db|
+---+----+       |       +--------------------+
    |       +----+----+
    |       |         |
    |       v         v
    |  +---------+  +---------------+
    |  | LLM     |  | AgentTool     |
    |  | Provider|  | Executor      |
    |  | (Gemini |  | (5 allowed    |
    |  | Compat) |  |  tools only)  |
    |  +---------+  +-------+-------+
    |                       |
    v                       v
+----------------------------------+
|     TMSService + HTTPX Client    |
|  (30 req/min limiter, retries,   |
|   Retry-After, Idempotency-Key)  |
+----------------+-----------------+
                 | HTTPS
                 v
+----------------------------------+
|   Dellivery TMS API (Sandbox)    |
+----------------------------------+
```

---

## 6. Technology Stack

- **Frontend:** React 18, Vite 6, JavaScript (ES6+), Tailwind CSS 3, React Router DOM 6, Lucide React, Fetch API
- **Backend:** Python 3.13, FastAPI, Pydantic v2, Uvicorn, python-dotenv
- **Database / Persistence:** SQLite via Python standard-library `sqlite3` (WAL mode, `BEGIN IMMEDIATE` transactions, foreign keys enabled). **SQLAlchemy is not used.**
- **HTTP Client:** HTTPX (`httpx.AsyncClient`)
- **LLM Integration:** OpenAI-compatible Chat Completions endpoint (configured locally for Gemini) plus `MockLLMProvider` for offline tests
- **Testing:** Pytest (`243` backend tests passing)

---

## 7. Repository Structure

```text
.
├── app/
│   ├── main.py                      # FastAPI entry point, CORS, request-ID middleware, routers
│   ├── core/
│   │   ├── config.py                # Pydantic Settings loaded from .env
│   │   ├── exceptions.py            # Global AppError classes and JSON handlers
│   │   └── logging_config.py        # Logging setup and phone-number redaction
│   ├── integrations/
│   │   ├── idempotency_store.py     # Persistent SQLite TMS write idempotency store
│   │   ├── tms_client.py            # Async HTTPX TMS client (rate limit, retry, pagination)
│   │   └── tms_exceptions.py        # Structured TMS exception types
│   ├── models/                      # Pydantic schemas (ndr, conversation, agent, eval, ops, common)
│   ├── routers/                     # FastAPI routes (health, ndr, conversations, eval, ops)
│   └── services/
│       ├── agent_service.py         # Step 2 intent detection & reply drafting
│       ├── agent_tools.py           # Strict 5-tool wrapper around TMSService
│       ├── conversation_service.py  # Conversation/message validation & service layer
│       ├── conversation_store.py    # SQLite conversation/message persistence & lease locking
│       ├── eval_service.py          # Challenge evaluation API service
│       ├── eval_session_store.py    # In-memory per-session TMS API key store
│       ├── health_service.py        # Health check service
│       ├── llm_exceptions.py        # Structured LLM error types
│       ├── llm_provider.py          # OpenAI-compatible & Mock LLM providers + bounded retry
│       ├── ndr_dataset_service.py   # Local JSONL reader for /api/v1/dev/ndrs
│       ├── ndr_workflow.py          # Deterministic NDR state machine & confirmation gates
│       ├── ops_service.py           # Ops read APIs, KPI aggregation, background refresh, takeover
│       ├── pii_guard.py             # PII masking & prompt-injection detection
│       ├── response_safety.py       # Blocks unsupported refund/discount/payment promises
│       ├── tms_exceptions_compat.py # Uncertain TMS error classification
│       └── tms_service.py           # Business validation & idempotent TMS write orchestration
├── frontend/
│   ├── .env.example                 # Frontend API base URL template
│   ├── package.json
│   └── src/
│       ├── App.jsx                  # Route definitions
│       ├── main.jsx                 # React root (StrictMode enabled)
│       ├── api/opsClient.js         # Centralized Fetch API client
│       ├── components/              # KpiCard, Layout, StateViews, StatusBadge, TakeoverPanel, TimelineView
│       └── pages/                   # DashboardPage, NdrManagementPage, ShipmentDetailPage, ConversationsPage, ConversationDetailPage
├── reports/
│   ├── eval_summary.json            # First 300-case Gemini 3.5 Flash-Lite benchmark
│   ├── eval_smoke_reliability_v2.json # 10-case paced smoke benchmark
│   └── eval_summary_v2.json         # Paced 300-case benchmark (hit Gemini quota at CONV174)
├── scripts/
│   ├── run_eval.py                  # Offline evaluation harness (mocked TMS)
│   ├── test_tms_connection.py       # Bounded read-only TMS sandbox connectivity check
│   ├── create_sandbox_test_shipments.py # Dry-run-default synthetic NDR creator
│   └── verify_tms_writes.py         # Dry-run-default sandbox write verification script
├── tests/                           # 20 pytest test modules (243 tests)
├── .env.example                     # Backend environment variable template
└── requirements.txt                 # Python dependencies
```

---

## 8. Prerequisites

- Windows PowerShell (5.1 or 7+)
- Python 3.13 (or compatible Python 3.11+)
- Node.js 18+ and npm
- A Dellivery TMS sandbox API key (optional for unit tests, required for live TMS reads)
- An OpenAI-compatible LLM API key (e.g., Gemini) for live AI turns (not required for tests or mocked workflows)

---

## 9. Installation & Setup (Windows PowerShell)

From the repository root:

```powershell
# 1. Create and activate a Python virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install backend dependencies
pip install -r requirements.txt

# 3. Create backend environment config from template (then edit values safely)
Copy-Item .env.example .env

# 4. Install frontend dependencies
Set-Location frontend
npm install

# 5. Create frontend environment config from template
Copy-Item .env.example .env.local
Set-Location ..
```

---

## 10. Environment Variable Configuration

Never commit real `.env` or `.env.local` files or expose API keys in logs or frontend variables.

### Backend (`.env`, see `.env.example`)

| Variable | Default / Example | Purpose |
|---|---|---|
| `APP_NAME` | `Dellivery Rescue AI` | Application name |
| `APP_VERSION` | `0.1.0` | Application version |
| `APP_ENV` | `development` | Environment label |
| `DEBUG` | `true` | Debug mode toggle |
| `HOST` / `PORT` | `127.0.0.1` / `8000` | Server bind address |
| `API_V1_PREFIX` | `/api/v1` | Prefix for versioned routes |
| `CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173,...` | Allowed frontend origins |
| `LOG_LEVEL` | `INFO` | Logging verbosity |
| `NDR_DATASET_PATH` | `data/ndr_events.jsonl` | Local dev-only NDR dataset |
| `TMS_BASE_URL` | `https://d2fx6o52qv8n2b.cloudfront.net` | Dellivery TMS base URL |
| `TMS_API_KEY` | *(placeholder)* | Bearer token for TMS API |
| `TMS_TIMEOUT` | `10` | Per-request HTTP timeout (seconds) |
| `TMS_MAX_RETRIES` | `3` | Retry count for transient TMS errors |
| `TMS_OPERATION_TIMEOUT_SECONDS` | `45` | Hard deadline for a complete TMS write |
| `TMS_OPERATION_LEASE_SECONDS` | `90` | SQLite lease (must be ≥ deadline + 15s) |
| `DATABASE_URL` | *(blank / Render URL)* | Optional PostgreSQL connection string (`postgres://` normalized to `postgresql://`). When set, uses PostgreSQL for conversations & TMS idempotency; otherwise uses SQLite |
| `IDEMPOTENCY_DB_PATH` | `data/tms_operations.db` | Local SQLite DB for TMS write idempotency (used when `DATABASE_URL` is unset) |
| `CONVERSATIONS_DB_PATH` | `data/conversations.db` | Local SQLite DB for conversations & messages (used when `DATABASE_URL` is unset) |
| `LLM_PROVIDER` | `openai` or `mock` | Primary provider is `openai` (Gemini/OpenAI-compatible); `mock` is for unit tests only |
| `LLM_API_KEY` | *(placeholder)* | Private Gemini/OpenAI-compatible API key (never commit) |
| `LLM_MODEL` | `gpt-4o-mini` | Model name (evaluated locally with `gemini-3.5-flash-lite`) |
| `LLM_BASE_URL` | `https://api.openai.com/v1` | OpenAI-compatible Chat Completions base URL |
| `LLM_TIMEOUT_SECONDS` | `15` | Per-attempt LLM HTTP timeout |
| `LLM_MAX_ATTEMPTS` | `3` | Max attempts for transient LLM errors |
| `LLM_TOTAL_DEADLINE_SECONDS` | `60` | Hard deadline across retries |
| `LLM_MAX_RETRY_AFTER_SECONDS` | `15` | Cap on honored `Retry-After` waits |
| `LLM_BASE_BACKOFF_SECONDS` | `0.75` | Initial exponential backoff |
| `LLM_MAX_BACKOFF_SECONDS` | `8` | Max backoff between retries |
| `AGENT_CONFIDENCE_THRESHOLD` | `0.6` | Below this, intent downgrades to `UNCLEAR` |
| `OPS_CACHE_TTL_SECONDS` | `20` | TTL for short-lived ops caches (validated 15–30s) |
| `OPS_SNAPSHOT_TTL_SECONDS` | `180` | TTL for full NDR/metrics snapshot cache (validated 30–3600s) |
| `DEMO_MOCK_TMS` | `false` | Independent mock TMS toggle (`true` routes reads/writes to in-process `DemoMockTMSTransport` labelled `MOCK TMS`) |
| `OPS_AUTH_ENABLED` | `false` | Defaults to `false` so the public app (`https://dell-ivery-ai-one.vercel.app/`) works without a login prompt. Set `true` with `OPS_API_KEYS` to enforce strict fail-closed Bearer-token RBAC |
| `OPS_API_KEYS` | *(empty / secret)* | Comma-separated `token:operator_id:role` entries (`viewer`, `operator`, `admin`). Never commit real tokens |
| `CUSTOMER_SESSION_SECRET` | *(empty / secret)* | HMAC-SHA256 signing secret for short-lived conversation-scoped customer chat tokens (`X-Customer-Session-Token`). Never expose to the frontend |
| `CUSTOMER_SESSION_TTL_SECONDS` | `3600` | Lifetime of issued customer session tokens (seconds) |
| `ENABLE_API_DOCS` | `true` (dev) / `false` (prod) | Controls `/docs`, `/redoc`, and `/openapi.json` (disabled automatically when `APP_ENV=production`) |
| `INBOUND_RATE_LIMIT_PER_MINUTE` | `120` | Per-IP sliding-window limit across API routes (skips `/health` and `OPTIONS`) |
| `TRUST_PROXY_HEADERS` | `false` | Set `true` only behind a trusted reverse proxy (e.g., Render) to read the rightmost `X-Forwarded-For` entry |

> **Safe Video Recording Mode (Real Gemini + Mock TMS):**
> Keep your private Gemini `LLM_API_KEY`, `LLM_PROVIDER=openai`, `LLM_BASE_URL`, and `LLM_MODEL` in `.env`, and start the backend with `$env:DEMO_MOCK_TMS="true"` so real AI turns execute safely with zero live TMS `POST` requests. Set `DEMO_MOCK_TMS=false` only when intentionally targeting live/sandbox Dellivery TMS.

#### Operator Authentication & RBAC Roles

- **`viewer`:** Read-only access to `/api/v1/ops/{ndrs,shipments/{awb},conversations,conversations/{id}/timeline,metrics,me}`. Cannot mutate conversations or send messages (`403 Forbidden`).
- **`operator`:** All `viewer` permissions plus `POST /api/v1/ops/conversations/{id}/{escalate,takeover,release,reply}` and `POST /api/v1/conversations`. Operator identity for audit trails is derived strictly from the authenticated token (`operator_id` in the request body is never trusted when auth is enforced).
- **`admin`:** Same API permissions as `operator` (reserved for administrative role separation).
- **Public non-sensitive endpoints:** `GET /health` and `GET /api/v1/ops/demo-status`.
- **Official challenge evaluation API (`/api/eval/*`):** Request and response contracts remain unchanged (protected by inbound rate limiting).

#### Customer Session Bootstrap Security

- Customer browsers **never receive or store operator credentials**.
- Call `POST /api/v1/conversations/customer-sessions` to create a fresh conversation (server always generates a new UUID, ignoring client-supplied `conversation_id`) and receive a short-lived HMAC-SHA256 `X-Customer-Session-Token` response header scoped strictly to that conversation.
- Subsequent `POST /api/v1/conversations/{conversation_id}/messages` requests accept either a valid `operator`/`admin` Bearer token **or** that conversation's `X-Customer-Session-Token`. Expired/tampered tokens return `401`; using a token on another conversation returns `403`.
- Bootstrap is protected by a dedicated stricter per-IP limit (`10 req/min`).

### Frontend (`frontend/.env.local`, see `frontend/.env.example`)

| Variable | Example | Purpose |
|---|---|---|
| `VITE_API_BASE_URL` | `http://127.0.0.1:8000` | Backend API base URL (no trailing slash) |

---

## 11. Running the Backend & Frontend

### Start Backend

```powershell
.\.venv\Scripts\uvicorn.exe app.main:app --reload
```

Interactive OpenAPI docs are available at `http://127.0.0.1:8000/docs`.

### Start Frontend

In a second PowerShell terminal:

```powershell
Set-Location frontend
npm run dev
```

Open `http://127.0.0.1:5173`.

### Production Build (Frontend)

```powershell
Set-Location frontend
npm run build
```

### Production Deployment on Render

- **Build command:** `pip install -r requirements.txt`
- **Start command:** `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
- **Health check path:** `/health`
- **Recommended Render environment variables:**
  - `APP_ENV=production`, `DEBUG=false`, `ENABLE_API_DOCS=false`
  - `CORS_ORIGINS=https://dell-ivery-ai-one.vercel.app`
  - `DATABASE_URL=<Render PostgreSQL URL>` (`postgres://` URLs are normalized automatically to `postgresql://`)
  - `OPS_AUTH_ENABLED=false` (public browsing mode — set `true` and add `OPS_API_KEYS` only if you want operator login protection)
  - `CUSTOMER_SESSION_SECRET=<strong-random-secret>`, `CUSTOMER_SESSION_TTL_SECONDS=3600`
  - `INBOUND_RATE_LIMIT_PER_MINUTE=120`, `TRUST_PROXY_HEADERS=true`
  - `LLM_PROVIDER=openai`, `LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai`, `LLM_MODEL=<your-model>`, `LLM_API_KEY=<private-key>`
  - `TMS_BASE_URL=https://d2fx6o52qv8n2b.cloudfront.net`, `TMS_API_KEY=<private-key>`, `DEMO_MOCK_TMS=false`

*(No operator login or Bearer token is required in the frontend by default. Secrets remain strictly backend-only; PII masking, inbound rate limiting, CORS restrictions, confirmation gates, and conversation-scoped customer tokens remain active.)*

### Run Backend Tests

```powershell
.\.venv\Scripts\pytest.exe -v
```

Latest verified suite result: **`275 passed, 1 warning`** (pre-existing `StarletteDeprecationWarning`).

---

## 12. API Documentation & Key Endpoints

### Health & Meta
- `GET /` — API metadata and documentation URLs
- `GET /health` — Backend health check

### Local Development Dataset Only (`/api/v1/dev/ndrs`)
- `GET /api/v1/dev/ndrs` — Filterable local JSONL records (`ndr_events.jsonl`)
- `GET /api/v1/dev/ndrs/search` — Search local dev dataset
- *(Not used as the production/live TMS shipment source.)*

### Conversations & AI Workflow (`/api/v1/conversations`)
- `POST /api/v1/conversations/customer-sessions` — Public rate-limited (`10 req/min`) customer session bootstrap creating a fresh server-generated conversation ID and issuing `X-Customer-Session-Token`
- `POST /api/v1/conversations` — Create a conversation for an AWB (requires `operator`/`admin` Bearer token when auth is enforced)
- `GET /api/v1/conversations/{conversation_id}` — Fetch conversation state
- `GET /api/v1/conversations/{conversation_id}/messages` — Fetch chronological message history
- `POST /api/v1/conversations/{conversation_id}/messages` — Process a customer message through `NDRWorkflowService` (accepts `operator`/`admin` Bearer token **or** conversation-scoped `X-Customer-Session-Token`)
  - Accepts `{"text": "...", "client_message_id": "<optional opaque id>"}`
  - Returns `conversation_id`, `detected_intent`, `detected_language`, `confidence`, `agent_reply`, `conversation_status`, `workflow_stage`, and optional `action_result`

### Official Challenge Evaluation API (`/api/eval`)
- `POST /api/eval/conversations` — Accepts `{"awb": "...", "tms_api_key": "..."}`; fetches live shipment/NDR using that session's key (held in memory only, never persisted or logged) and returns `{"conversation_id": "...", "messages": [{"text": "..."}]}`
- `POST /api/eval/conversations/{conversation_id}/messages` — Accepts `{"text": "..."}`; runs the full workflow and returns `{"messages": [{"text": "..."}]}`

### Operations Dashboard APIs (`/api/v1/ops`)
- `GET /api/v1/ops/metrics?refresh=false` — Non-blocking KPIs & breakdowns (`by_reason`, `by_brand`) backed by `OpsMetricsSnapshotStore`
- `GET /api/v1/ops/ndrs?reason_code=&brand=&status=&conversation_status=&q=&offset=0&limit=50&refresh=false` — Non-blocking live NDR list sharing the same snapshot as `/metrics`
- `GET /api/v1/ops/shipments/{awb}` — Sanitized live shipment detail, chat summary, and TMS operation records
- `GET /api/v1/ops/conversations?awb=&status=&reason_code=&language=&offset=0&limit=50` — Lightweight SQLite-only conversation listing
- `GET /api/v1/ops/conversations/{conversation_id}/timeline` — Chronological merged timeline (TMS events, messages, ops events, TMS operations)
- `POST /api/v1/ops/conversations/{conversation_id}/escalate` — Mark conversation escalated
- `POST /api/v1/ops/conversations/{conversation_id}/takeover` — Claim human takeover (pauses AI & TMS writes)
- `POST /api/v1/ops/conversations/{conversation_id}/reply` — Save human operator reply (`sender="operator"`)
- `POST /api/v1/ops/conversations/{conversation_id}/release` — Release back to AI without executing pending writes

---

## 13. Database & Persistence Details

Two separate SQLite databases are used (both configured with `WAL` mode, `foreign_keys = ON`, `busy_timeout = 5000`, and explicit `BEGIN IMMEDIATE` transactions):

1. **`data/conversations.db`** (`SQLiteConversationStore`)
   - `conversations`: `conversation_id`, `awb`, `ndr_reason`, `customer_language`, `conversation_status` (`active`, `resolved`, `escalated`, `closed`), `current_step`, `structured_outcome` (JSON), `created_at`, `updated_at`.
   - `messages`: `message_id`, `conversation_id`, `sender` (`customer`, `agent`, `operator`), `message_text`, `detected_intent`, `client_message_id`, `processing_status` (`pending` / `completed` / legacy `NULL`), `created_at`.
   - Backward-compatible migrations run automatically on initialization for legacy `messages.sender` CHECK constraints and for adding `client_message_id` + `processing_status`.
   - Unique partial index: `(conversation_id, client_message_id) WHERE client_message_id IS NOT NULL`.
2. **`data/tms_operations.db`** (`SQLiteIdempotencyStore`)
   - Tracks every TMS write operation with `operation_id`, `operation_type`, `awb`, `payload_hash` (SHA-256), `idempotency_key`, `status` (`pending`, `succeeded`, `failed`), `owner_id`, `lease_expires_at`, `created_at`, `updated_at`, and phone-redacted `error_summary`.

No raw API keys, customer phone numbers, names, emails, or street addresses are stored as dedicated columns.

---

## 14. TMS Integration, Retries, Rate Limiting & Idempotency

Handled strictly through `app/integrations/tms_client.py` and `app/services/tms_service.py`:

- **Authentication:** `Authorization: Bearer <key>` loaded from environment (or per-session for `/api/eval/*`).
- **Rate Limiting:** Module-level sliding-window rate limiter enforcing **30 requests/minute per API key** (keyed by SHA-256 hash).
- **Pagination:** Follows `next_page` until `null`, with loop detection and safety page limit (`max_pages=200`).
- **Retries & Backoff:** Exponential backoff for transient `5xx`, timeouts, and connection errors; honors HTTP `429` `Retry-After` headers (seconds or HTTP-date) capped at `max_retry_after` so requests never sleep indefinitely. Permanent `4xx` errors are not retried.
- **Write Idempotency:**
  - Every `POST` write sends an `Idempotency-Key` persisted in SQLite **before** the HTTP request.
  - The exact same key is reused across retries, timeouts, and process restarts.
  - Cross-process safety uses `BEGIN IMMEDIATE`, owner-fenced updates (`WHERE operation_id = ? AND owner_id = ?`), and a hard operation deadline (`45s` default) shorter than the SQLite lease (`90s` default).
  - Uncertain outcomes (`timeout`, `429`, `5xx`, connection drop, invalid JSON) stay `pending` rather than assuming failure or retrying with a new key.
- **`PREPAID_PENDING` Semantics:** Switching COD to prepaid returns `payment_mode = "PREPAID_PENDING"`. This means payment initiation only—it is **never** counted as completed payment or a rescued shipment in dashboard KPIs.

### Non-Blocking Operations Refresh
Both `GET /api/v1/ops/metrics` and `GET /api/v1/ops/ndrs` share a single tenant-isolated `OpsMetricsSnapshotStore` with single-flight background refreshes. Cold requests return immediately (`metrics_available=false` / `data_available=false`, `refreshing=true`) instead of blocking on ~41 TMS pages. Failed refreshes preserve the last valid complete snapshot and stop auto-retrying until manually forced (`?refresh=true`).

---

## 15. AI Workflow Explanation

1. **Pre-LLM Safety Gates:** Checks `opted_out`, explicit `STOP` opt-out, active `human_takeover`, `executing_uncertain`, and `awaiting_confirmation` deterministically before calling the LLM.
2. **Pre-LLM Persistence & Incoming Idempotency:**
   - Captures prior conversation history first so the current message appears **exactly once** in the LLM prompt.
   - Persists the customer message as `processing_status = "pending"` before invoking the LLM.
   - Rejects phone-number-like `client_message_id` values (`422`).
   - Allows safe retry of a failed `pending` message with the same `client_message_id` and exact same text; returns `409 IDEMPOTENCY_PAYLOAD_MISMATCH` if text differs; returns `409 DUPLICATE_CLIENT_MESSAGE` once completed.
   - Protects concurrent turns with an owner-fenced AI processing lease (`135s` default) plus automatic heartbeat renewal.
3. **LLM Analysis:** Sends PII-masked minimal context to the configured LLM provider with bounded retries (up to 3 attempts, `60s` hard deadline). Outputs must validate strictly against `AgentLLMOutput` (`extra="forbid"`).
4. **Deterministic Routing & Confirmation:** Python validates dates (today through +3 days IST, excluding Sunday), slots (`morning`, `afternoon`, `evening`), and pincodes (`valid === true` and `serviceable === true`), then asks for explicit customer confirmation before executing any TMS write via `AgentToolExecutor`.
5. **Response Safety:** `enforce_response_safety()` blocks unsupported refund, discount, compensation, or premature payment/action-completion claims before saving the agent reply and marking the customer message `completed`.

---

## 16. Human Takeover Workflow

- Operators interact through **Conversation Detail** (`TakeoverPanel.jsx`) or `/api/v1/ops/conversations/{id}/{escalate,takeover,reply,release}`.
- **Takeover active:** Customer messages are still persisted so operators see them, while automatic AI replies, LLM calls, and automatic TMS writes are paused. Pending workflow slots and operation IDs are preserved intact.
- **STOP during takeover:** Explicit `STOP` / opt-out requests remain active even while a human owns the thread.
- **Release:** Clears takeover ownership without executing any pending TMS writes automatically.
- **Timeline:** Records escalation, takeover, operator messages (`sender="operator"`), and release events chronologically.
- **Important security note:** Production-grade operator authentication/authorization (SSO/JWT/RBAC) is **not** implemented yet; `operator_id` is supplied by the console UI for audit tagging.

---

## 17. Evaluation Methodology & Actual Benchmark Results

Offline evaluation uses `scripts/run_eval.py` against `sample_conversations.jsonl` (**300 conversations**) with **TMS completely mocked** (zero live TMS writes). Scoring separates intent accuracy, outcome accuracy, expected actions completed/missed, unauthorized tool executions, correctly withheld actions, LLM errors, and parse-validation failures.

### Recorded Benchmark Reports (`reports/`)

| Report | Conversations | Intent Accuracy | Outcome Accuracy | Actions Completed / Missed | Unauthorized Writes | Correctly Withheld | LLM Errors | Parse Failures | Avg / p50 / p95 / Max Latency |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `eval_summary.json` *(v1, unpaced)* | 300 | **88.17%** (231/262) | **88.53%** (247/279) | 200 / 24 | **0** | 76 | 32 | — | 5,316 ms avg / 501,960 ms max *(before hard deadline fix)* |
| `eval_smoke_reliability_v2.json` *(10-case smoke, paced 4.5s)* | 10 | **100.0%** (9/9) | **100.0%** (9/9) | 9 / 0 | **0** | 1 | **0** | **0** | 3,310.8 / 2,815.9 / 5,994.4 / 6,209.8 ms |
| `eval_summary_v2.json` *(v2, paced 4.5s)* | 300 | **62.98%** (165/262) | **61.29%** (171/279) | 140 / 84 | **0** | 76 | **108** | **0** | 3,487.1 / 3,788.7 / 5,902.8 / 10,585.9 ms |

**Why v2 shows lower overall accuracy despite zero parse failures:**
- Every non-error conversation evaluated in v2 succeeded (`0` parse validation failures and `0` unauthorized tool executions across all 300 conversations).
- However, the free-tier Gemini API hit **HTTP 429 quota exhaustion** (`324` `http_429` attempts, `32` `http_503` attempts → `108` final LLM failures).
- The hard deadline fix worked as intended: max latency dropped from **501,960 ms** (v1) to **10,585.9 ms** (v2).
- **Do not interpret these reports as 300/300 = 100% live accuracy.**

To run the offline evaluation harness (mocked TMS):

```powershell
.\.venv\Scripts\python.exe scripts\run_eval.py --min-interval-seconds 4.5
```

---

## 18. Safety & Failure Handling

- **Gemini / LLM HTTP 429, timeout, or malformed JSON:** Customer message remains safely persisted with `processing_status="pending"`; API returns HTTP `502`/`504`; AI lease is released; workflow state is untouched; zero TMS writes occur; exact-match retry with the same `client_message_id` resumes cleanly without duplicating the message.
- **TMS HTTP 500, 429, or timeout on confirmed write:** Operation stays `pending` in SQLite, conversation transitions to `executing_uncertain`, and duplicate writes are blocked.
- **Invalid/unserviceable pincode:** Rejected before any address-update `POST` is sent.
- **Prompt injection:** Treated as untrusted input; cannot override `SYSTEM_PROMPT`, authorize writes, or bypass explicit confirmation.
- **No silent local fallback:** Live ops endpoints never silently substitute `data/ndr_events.jsonl` when TMS fails.

---

## 19. Known Limitations & Future Improvements

- **Gemini free-tier quota:** Live LLM requests can return HTTP `502` (upstream `429`) when free-tier quota is exhausted. Using a paid tier or alternate OpenAI-compatible provider resolves this.
- **In-memory rate limiter & snapshot store:** `InboundRateLimiter` and `OpsMetricsSnapshotStore` are in-memory per worker process (reset on restart). Multi-worker/multi-instance scaling would require shared storage such as Redis.
- **Frontend dependencies:** `npm audit` previously reported advisories in `react-router-dom@6.28.1` / `react-router@6.x` whose only automated fix is a breaking upgrade to v7 (intentionally deferred).
- **No payment-completion webhook:** `PREPAID_PENDING` remains pending until the TMS updates payment completion externally.
- **Incoming `client_message_id` is opt-in:** Legacy callers omitting it remain compatible, so client-side HTTP retries without an ID are not deduplicated.
- **Browser E2E automation:** Automated browser UI testing has not been run in CI (Playwright/Vitest not installed; manual Chrome remote debugging was unavailable).

---

## 20. Demo Walkthrough

1. Start the backend (`.\.venv\Scripts\uvicorn.exe app.main:app --reload`) and frontend (`npm run dev` inside `frontend/`).
2. Open `http://127.0.0.1:5173`:
   - **Dashboard (`/`):** Shows immediate shell + syncing indicator on cold cache, then populates live KPIs (`Total NDRs`, `Rescued`, `RTO Confirmed`, `Pending Chats`, `Rescue Rate`), reason/brand breakdowns, and metric definitions.
   - **NDR Management (`/ndrs`):** Shares the same live snapshot; demonstrate non-PII search (AWB, brand, city), reason/status/chat filters, and pagination.
   - **Shipment Detail (`/shipments/:awb`):** Inspect sanitized shipment state, indicators, timeline, and read-only TMS operation records (no phone numbers, API keys, or raw idempotency keys).
   - **Conversations (`/conversations`):** Open persisted threads (`GET /api/v1/ops/conversations` runs lightweight SQLite-only reads in ~32–41 ms).
   - **Conversation Detail (`/conversations/:id`):** Inspect chronological timeline, demonstrate **Escalate → Takeover → Operator Reply → Release** without executing pending TMS writes.
3. For live LLM-free demos while Gemini quota is exhausted, run the full mocked backend test suite (`.\.venv\Scripts\pytest.exe -v`) to demonstrate all 5 NDR workflows, confirmation gates, STOP opt-out, idempotent retries, and failure safety.

---

## 21. Screenshots

### Operations Dashboard
![Operations Dashboard](docs/screenshots/dashboard.jpg)

### NDR Management
![NDR Management](docs/screenshots/ndr-management.jpg)

### Shipment Detail
![Shipment Detail](docs/screenshots/shipment-detail.jpg)

### Conversation Detail & Human Intervention
![Conversation Detail](docs/screenshots/conversation-detail.jpg)

### Customer Chat Demo (`/demo/chat`)
*Screenshot pending — upload a capture of `/demo/chat` to add it here.*
