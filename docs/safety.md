# Safety, Privacy & Reliability

Dellivery Rescue AI handles customer messages and delivery operations. Safety is enforced through backend validation, restricted LLM context, explicit customer confirmation, persistent idempotency, and opt-out handling.

The LLM helps interpret customer messages, but it does not independently authorize delivery operations. Critical business decisions and TMS write-backs are controlled by backend logic.

## 1. Personally Identifiable Information (PII) Protection

Customer messages may contain phone numbers, email addresses, delivery details, and other personal information.

### Implemented protections

- **PII redaction:** `app/services/pii_guard.py` masks detected phone numbers, email addresses, bearer tokens, and secrets before constructing LLM context.
- **Minimal context:** The LLM receives only the conversation history and information required to interpret the current message.
- **Address and identity exclusion:** Customer identity, AWB, and delivery address are excluded from the LLM context.
- **Pincode preservation:** Pincodes are retained when needed for address validation.
- **Restricted search:** NDR search uses non-PII fields: AWB, NDR ID, brand, reason code, city, and shipment status.
- **Secret management:** API credentials are loaded through environment configuration rather than hardcoded into application source code.

### Data flow

1. The customer submits a message.
2. The backend persists the message.
3. `pii_guard.py` prepares a restricted, PII-masked context.
4. The LLM receives the sanitized context.
5. The backend validates the structured LLM response before processing it.

**Important:** PII masking is a defensive layer, not a guarantee that every possible sensitive value will be detected. Customer messages are still stored in the conversation database.

## 2. Explicit Customer Confirmation

The agent must not perform a delivery operation merely because the LLM identifies a possible customer intention.

### Reattempt workflow

1. The customer requests a different delivery date or time.
2. The LLM extracts the requested details into a structured response.
3. Backend validation checks the requested date and delivery slot.
4. The agent summarizes the proposed delivery arrangement.
5. The customer must explicitly confirm the proposed arrangement.
6. Only after confirmation can the backend initiate the TMS operation.

Example:

- Customer: "Please deliver tomorrow afternoon."
- Agent: "Would you like us to schedule delivery for tomorrow afternoon? Please reply 'Yes, correct' to confirm."
- Customer: "Yes, correct."
- Backend: Validates the confirmation and initiates the reattempt operation.

### Additional safeguards

- Delivery dates are validated against the allowed date range using IST.
- Sundays are excluded from permitted reattempt dates.
- Delivery slots are validated against supported values.
- Address changes require the required address details and pincode validation.
- Pincode validation fails closed: both `valid` and `serviceable` must explicitly be `true`.
- An unconfirmed operation must not trigger a TMS write.

The confirmation step is enforced by backend workflow state, not by relying on the LLM to remember whether the customer has confirmed.

## 3. Idempotency and Duplicate-Operation Prevention

Network failures can occur after a TMS request has been sent. A timeout does not necessarily mean the operation failed.

Dellivery Rescue AI uses persistent idempotency to prevent duplicate operations.

### Conversation-message idempotency

- Customer messages can include a `client_message_id`.
- A unique database constraint prevents duplicate message identifiers within a conversation.
- Retrying the same pending message with the same identifier and text resumes processing.
- Reusing an identifier with different text is rejected.
- Replaying an already completed message is rejected.

### TMS-operation idempotency

TMS write operations are tracked in `data/tms_operations.db`.

The implementation includes:

- Persistent operation records.
- Canonical payload hashing to detect conflicting requests.
- Stable idempotency keys across retries.
- Atomic operation claims using SQLite `BEGIN IMMEDIATE`.
- Owner and lease checks to prevent concurrent execution.
- Owner-fenced updates to prevent stale workers from changing operation state.

### Uncertain outcomes

If a TMS request times out or returns an uncertain error such as HTTP 429 or 5xx:

1. The operation remains `pending`.
2. The original idempotency key is preserved.
3. The conversation enters `executing_uncertain`.
4. The system does not assume that the TMS operation failed.
5. Duplicate writes are blocked while the outcome is uncertain.

A successful operation is marked `succeeded` only after the TMS confirms success.

This prevents the agent from blindly repeating a delivery operation when the original request may already have been processed.

## 4. STOP and Customer Opt-Out

Customers must be able to stop automated communication.

### Implemented behavior

- The system recognizes the `STOP` opt-out command.
- The opt-out operation is handled through backend workflow logic.
- The customer's opt-out status is written to the TMS.
- Subsequent automated engagement is blocked for opted-out customers.
- STOP handling remains available during human takeover.

The opt-out flow does not depend on the LLM to decide whether the customer should be allowed to stop communication.

## 5. Human Takeover and Operator Safety

Human operators can take control of conversations when automated handling is unsuitable.

### Implemented safeguards

- Conversations support escalation, takeover, operator replies, and release.
- Customer messages are persisted during human takeover.
- AI replies, LLM calls, and automated TMS writes are blocked while an operator controls the conversation.
- Atomic database operations and processing leases prevent concurrent AI/operator handling.
- Operator messages are included in the conversation timeline.
- STOP handling remains available during takeover.

### Current limitation

Operator authentication and role-based access control (RBAC) are not yet implemented. The current operator endpoints accept an `operator_id` in the request body. Production deployment requires authenticated operator identities and authorization checks.

## 6. LLM and External-Service Reliability

The LLM is treated as an unreliable external dependency.

Implemented protections include:

- Structured output validation using application schemas.
- Bounded retries for transient errors.
- Retry handling for rate limits, timeouts, connection failures, and selected server errors.
- Request deadlines and retry limits.
- No retries for permanent client errors or invalid structured responses.
- Safe handling of LLM failures without silently advancing the conversation workflow.

The LLM cannot directly access the TMS API. TMS operations are executed through backend services and validated business rules.

## 7. Testing and Verification

Safety behavior is covered by automated backend tests and isolated integration tests.

The verification suite includes:

- PII masking and safe LLM-context construction.
- Explicit confirmation before TMS writes.
- Invalid date, slot, and pincode rejection.
- Duplicate customer-message prevention.
- Idempotent TMS operation handling.
- Uncertain TMS outcomes and duplicate-write prevention.
- STOP opt-out handling.
- Human takeover and AI-operation blocking.
- Concurrent processing and lease ownership checks.

Mocked end-to-end verification also exercises successful reattempts, opt-outs, simulated HTTP 500/429 responses, and uncertain operations without issuing additional live TMS writes.

## 8. Production Limitations and Future Improvements

The current implementation is a challenge prototype. Before production deployment, the following areas require additional work:

- Operator authentication, authorization, and RBAC.
- Encryption-at-rest and formal database access controls.
- Defined customer-data retention and deletion policies.
- Security monitoring, audit-log retention, and incident response.
- Production WhatsApp or other customer-channel integration.
- Load testing and multi-instance deployment validation.
- Formal security testing and review of PII detection coverage.

## Safety Principle

**The LLM interprets customer intent; the backend controls actions.**

No delivery operation should be performed without validated details, explicit customer confirmation, and safe idempotent execution. When the outcome of an external operation is uncertain, the system must preserve that uncertainty rather than risk performing the operation twice.
