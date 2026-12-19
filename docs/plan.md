# Technical Architecture & Interface Plan (`docs/plan.md`)

Traces directly to `docs/constitution.md` and `docs/spec.md`. All implementations MUST adhere to the schemas, protocols, and function signatures defined below.

## 1. System Runtime & Turn-Buffer Lifecycle
- Upstream: Browser Mic (48 kHz) -> AudioWorklet (16 kHz Int16 mono PCM) -> WS `/ws/call/{session_id}` -> `LiveRequestQueue` -> ADK `Runner.run_live()` (Gemini Live BIDI).
- Downstream: ADK `Runner.run_live()` emits:
  - 24 kHz Int16 mono PCM audio -> WS binary out to browser.
  - `interrupted` event -> WS JSON flush to browser.
  - Tool calls -> `agent/tools.py` -> PostgreSQL.
  - Input/output transcriptions -> Volatile Turn State Buffer (RAM only) -> on `turn_complete` or `interrupted` -> `redact_pii()` + `evaluate_compliance()` -> PostgreSQL `call_audit_logs` -> WS JSON `audit_update` to UI.

### Latency (`TTFA`) & Turn-Buffer Rules
1. **TTFA Measurement Clock:** `upstream` records `last_user_speech_ts = time.perf_counter()` whenever incoming audio frames arrive after silence or when `input_transcription` updates. When `downstream` receives the first non-empty audio chunk for that turn (`ttfa_recorded == False`), it computes `ttfa_ms = int((time.perf_counter() - last_user_speech_ts) * 1000)` and sets `ttfa_recorded = True`.
2. **Volatile Turn Buffer:** Each WebSocket session maintains `user_transcript_buf: list[str]`, `agent_transcript_buf: list[str]`, and `last_tool_called: str | None` in memory. Fragments are appended as transcription events arrive and flushed through `redact_pii()` + `evaluate_compliance()` ONLY when `turn_complete` or `interrupted` fires.

## 2. PostgreSQL Schema & Seed Data (`db/init.sql`)
```sql
CREATE TABLE IF NOT EXISTS customers (
    customer_id SERIAL PRIMARY KEY,
    full_name VARCHAR(100) NOT NULL,
    phone VARCHAR(15) UNIQUE NOT NULL,
    pan_last4 VARCHAR(4) NOT NULL,
    kyc_status VARCHAR(24) NOT NULL CHECK (kyc_status IN ('VERIFIED', 'PENDING_VIDEO_KYC', 'REJECTED')),
    credit_score INT NOT NULL,
    existing_sip_inr INT NOT NULL DEFAULT 0,
    preapproved_loan_inr INT NOT NULL DEFAULT 0,
    pin_hash TEXT,
    failed_auth_attempts INT NOT NULL DEFAULT 0,
    locked_until TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS callbacks (
    callback_id SERIAL PRIMARY KEY,
    session_id VARCHAR(64),
    customer_id INT REFERENCES customers(customer_id) ON DELETE SET NULL,
    topic VARCHAR(120) NOT NULL,
    preferred_slot VARCHAR(60) NOT NULL,
    redacted_notes TEXT NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'SCHEDULED' CHECK (status IN ('SCHEDULED', 'CANCELLED')),
    cancelled_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS call_sessions (
    session_id VARCHAR(64) PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_at TIMESTAMPTZ,
    duration_sec INT,
    total_turns INT NOT NULL DEFAULT 0,
    barge_in_count INT NOT NULL DEFAULT 0,
    tool_calls_count INT NOT NULL DEFAULT 0,
    compliance_violations INT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS call_audit_logs (
    log_id SERIAL PRIMARY KEY,
    session_id VARCHAR(64) NOT NULL,
    speaker VARCHAR(16) NOT NULL CHECK (speaker IN ('USER', 'AGENT', 'SYSTEM')),
    raw_redacted_text TEXT NOT NULL,
    pii_detected_types TEXT[] NOT NULL DEFAULT '{}',
    compliance_status VARCHAR(32) NOT NULL CHECK (
        compliance_status IN ('COMPLIANT', 'PII_MASKED', 'VIOLATION_GUARANTEED_RETURN', 'AUTH_BLOCKED')
    ),
    ttfa_ms INT,
    server_ttfa_ms INT,
    client_ttfa_ms INT,
    tool_latency_ms INT,
    barge_in_flush_ms INT,
    turn_id INT,
    is_barge_in BOOLEAN NOT NULL DEFAULT FALSE,
    tool_called VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_audit_session_id ON call_audit_logs(session_id, log_id);

INSERT INTO customers (full_name, phone, pan_last4, kyc_status, credit_score, existing_sip_inr, preapproved_loan_inr)
VALUES
    ('Rohan Kulkarni', '9820112233', '4821', 'VERIFIED', 785, 15000, 650000),
    ('Priya Nair', '9819445566', '9034', 'PENDING_VIDEO_KYC', 742, 5000, 0),
    ('Amitabh Deshmukh', '9765001122', '1198', 'VERIFIED', 810, 25000, 1200000)
ON CONFLICT (phone) DO NOTHING;
```

## 3. WebSocket & REST Interface Contracts (`server/main.py`)

### 3.1 WebSocket Endpoint: `WS /ws/call/{session_id}?token=<session_token>`
- **Upstream (Client -> Server):**
  - Binary Frame (`bytes`): Raw 16 kHz, 16-bit signed little-endian mono PCM (`audio/pcm;rate=16000`). Ignored if server-side mute flag is active.
  - Text Frame (JSON):
    - `{"type": "mute", "muted": true | false}` (REQ-AUD-03)
    - `{"type": "client_metrics", "turn_id": int | null, "client_ttfa_ms": int | null, "barge_in_flush_ms": int | null}` (REQ-TEL-02, REQ-TEL-04)
    - `{"type": "dtmf_pin", "pin": "1234"}` (REQ-AUTH-01: verified directly by FastAPI, never forwarded to LLM)
    - `{"type": "dtmf_cancel"}` (REQ-AUTH-01)
    - `{"type": "callback_confirm", "confirmation_id": str, "decision": "confirm" | "cancel"}` (REQ-HITL-02)
    - `{"type": "end_call"}` (closes session cleanly)
- **Downstream (Server -> Client):**
  - Binary Frame (`bytes`): Raw 24 kHz, 16-bit signed little-endian mono PCM audio from Gemini Live.
  - Text Frame (JSON):
    - `{"type": "status", "state": "listening" | "speaking" | "interrupted" | "ended"}`
    - `{"type": "turn_start", "turn_id": int}` (REQ-TEL-04)
    - `{"type": "interrupted", "turn_id": int | null}` (REQ-AUD-02: instructs browser to drop queued playback audio immediately)
    - `{"type": "metrics", "turn_id": int, "ttfa_ms": 540}` (NFR-LAT-01)
    - `{"type": "audit_update", "log": { ...CallAuditLogDict including turn_id... }}` (REQ-UI-01, REQ-TEL-04)
    - `{"type": "request_pin", "masked_phone": "******2233", "full_name": "...", "attempts_remaining": 3}` (REQ-AUTH-01)
    - `{"type": "pin_result", "status": "VERIFIED" | "INVALID_PIN" | "LOCKED" | "CANCELLED" | "RATE_LIMITED", "attempts_remaining": int | null, "locked_until": str | null, "kyc_status": str | null, "full_name": str | null}` (REQ-AUTH-01, REQ-AUTH-03, REQ-SEC-03)
    - `{"type": "confirm_callback", "confirmation_id": str, "topic": str, "preferred_slot": str, "verification_state": "VERIFIED" | "UNVERIFIED", "expires_in_sec": 120}` (REQ-HITL-01)
    - `{"type": "callback_confirm_result", "status": "BOOKED" | "CANCELLED" | "EXPIRED" | "INVALID" | "ERROR", "callback_id": int | null, "deduplicated": bool | null}` (REQ-HITL-02)

### 3.2 REST Endpoints
- `POST /api/session` -> mints single-use `{"session_id": str, "session_token": str}` (REQ-SEC-01)
- `GET /api/audit/{session_id}` (requires `X-Session-Token` header or `?token=` query param) -> returns `{"session_id": str, "logs": [...], "callbacks": [...]}` scoped to `session_id` (REQ-SEC-01, REQ-SEC-02)
- `GET /api/metrics/summary` -> returns `{"total_sessions": int, "avg_ttfa_ms": int, "p50_ttfa_ms": int, "p95_ttfa_ms": int, "total_barge_ins": int, "compliance_pass_rate": float}` (REQ-UI-02, REQ-TEL-03; defensive `'AUTH_BLOCKED'` rows count as guardrail passes in `compliance_pass_rate`, not agent violations)

## 4. Python Module & Function Contracts

### 4.1 `compliance/pii_redactor.py`
```python
from pydantic import BaseModel

class RedactionResult(BaseModel):
    redacted_text: str
    detected_types: list[str]  # Ordered unique values from: "PAN", "AADHAAR", "PHONE", "ACCOUNT"

def redact_pii(text: str) -> RedactionResult:
    """
    Deterministic regex replacement executed in strict specificity order:
    1. PAN: r'\b[A-Za-z]{5}[0-9]{4}[A-Za-z]\b' -> '[PAN_REDACTED]'
    2. Aadhaar: r'\b[2-9]{1}[0-9]{3}[\s\-]?[0-9]{4}[\s\-]?[0-9]{4}\b' -> '[AADHAAR_REDACTED]'
    3. Indian Mobile: r'(?<!\d)(?:\+91[\s\-]?)?[6-9]\d{9}(?!\d)' -> '[PHONE_REDACTED]'
    4. Bank Account (9-18 digits not already masked): r'(?<!\d)\d{9,18}(?!\d)' -> '[ACCOUNT_REDACTED]'
    """
```

### 4.2 `compliance/policy_guard.py`
```python
def evaluate_compliance(speaker: str, redacted_text: str, pii_types: list[str]) -> str:
    """
    Returns one of:
    - 'VIOLATION_GUARANTEED_RETURN' if speaker == 'AGENT' and text matches prohibited return promises
      (e.g., 'guaranteed return', 'fixed return', 'pakka return', '100% safe return', 'assured return').
    - 'PII_MASKED' if len(pii_types) > 0.
    - 'COMPLIANT' otherwise.
    """
```

### 4.2b `compliance/auth.py`
```python
def validate_pin_format(pin: str) -> bool: ...  # Strictly ^\d{4}$
def hash_pin(pin: str) -> str: ...             # Salted hashlib.scrypt: scrypt$<salt_hex>$<digest_hex>
def verify_pin(pin: str, stored_hash: str) -> bool: ...  # Constant-time hmac.compare_digest
def mask_phone(phone: str) -> str: ...         # Returns ******2233
```

### 4.3 `db/repository.py`
```python
class DatabaseRepository:
    async def connect(self, dsn: str) -> None: ...
    async def close(self) -> None: ...
    async def get_customer_by_phone(self, phone: str) -> dict | None: ...
    async def get_customer_by_id(self, customer_id: int) -> dict | None: ...
    async def get_customer_auth_state(self, phone: str) -> dict | None: ...
    async def record_failed_pin_attempt(
        self, customer_id: int, max_attempts: int = 3, lockout_minutes: int = 15
    ) -> dict: ...
    async def reset_failed_pin_attempts(self, customer_id: int) -> None: ...
    async def insert_callback(
        self,
        customer_id: int | None,
        topic: str,
        preferred_slot: str,
        redacted_notes: str,
        session_id: str | None = None,
    ) -> tuple[int, bool]: ...
    async def cancel_callback(
        self, callback_id: int, session_id: str
    ) -> dict | None: ...
    async def insert_audit_log(
        self,
        session_id: str,
        speaker: str,
        raw_redacted_text: str,
        pii_detected_types: list[str],
        compliance_status: str,
        ttfa_ms: int | None = None,
        is_barge_in: bool = False,
        tool_called: str | None = None,
        server_ttfa_ms: int | None = None,
        client_ttfa_ms: int | None = None,
        tool_latency_ms: int | None = None,
        barge_in_flush_ms: int | None = None,
        turn_id: int | None = None,
    ) -> dict: ...
    async def upsert_session_start(self, session_id: str) -> None: ...
    async def finalize_session(self, session_id: str) -> dict | None: ...
    async def attach_client_metrics(
        self,
        session_id: str,
        client_ttfa_ms: int | None = None,
        barge_in_flush_ms: int | None = None,
        turn_id: int | None = None,
    ) -> dict | None: ...
    async def get_session_audit(self, session_id: str) -> dict: ...
    async def get_cortex_summary(self) -> dict: ...
```

### 4.4 `agent/hitl.py` & `agent/tools.py`
`agent/hitl.py` manages single-use session-scoped pending callbacks (`stage_pending_callback`, `peek_pending_callback`, `consume_pending_callback`, `clear_pending_callback`) with a 120-second TTL, atomic pop-on-use, overwrite on re-stage, and disconnect cleanup.

All deterministic tools measure wall-clock execution duration via `time.perf_counter()` and include `"tool_latency_ms": elapsed_ms` in their returned dictionary (`REQ-TEL-02`).

```python
async def verify_customer_kyc(phone: str, tool_context: ToolContext) -> dict:
    """
    Normalizes last 10 digits of phone and enforces DTMF PIN + session binding:
    - If session is already verified for a different phone: returns ACCESS_DENIED_CROSS_USER.
    - If session is verified for this phone: returns KYC-gated customer profile (omitting pin_hash).
    - If locked: returns ACCOUNT_LOCKED.
    - Otherwise sets pending_auth_phone / pending_auth_customer_id in session state and returns PIN_REQUIRED.
    """

async def calculate_sip_or_loan_plan(product_type: str, amount_inr: int, tenure_months: int) -> dict:
    """
    product_type: 'SIP' or 'LOAN'.
    - LOAN: Exact reducing-balance EMI at 11.5% p.a.
      EMI = P * r * (1+r)^n / ((1+r)^n - 1), where r = 0.115 / 12.
    - SIP: Illustrative future value at 10% and 12% p.a. monthly compounding, plus mandatory string:
      disclosure = "Mutual fund investments are subject to market risks; returns are illustrative and not guaranteed."
    """

async def book_rm_callback(
    customer_id: int | None, topic: str, preferred_slot: str, notes: str, tool_context: ToolContext | None = None
) -> dict:
    """
    Runs redact_pii() across topic/preferred_slot/notes, enforces session-bound authorization independently:
    - Unauthenticated (no verified_customer_id): forces customer_id = None, prepends '[UNVERIFIED] ' once to redacted_notes, sets verification_state = 'UNVERIFIED'.
    - Authenticated: rejects mismatched non-null customer_id != verified_customer_id with ACCESS_DENIED_CROSS_USER; otherwise uses verified_customer_id and verification_state = 'VERIFIED'.
    Stages pending confirmation via stage_pending_callback(session_id, ...) with zero DB writes and returns:
    {"status": "CONFIRMATION_REQUIRED", "confirmation_id": ..., "topic": ..., "preferred_slot": ..., "verification_state": ..., "expires_in_sec": 120, "tool_latency_ms": ...}.
    """

async def cancel_rm_callback(callback_id: int, tool_context: ToolContext | None = None) -> dict:
    """
    Safely parses callback_id (rejecting bool/non-int), scopes soft-cancel to tool_context.state['session_id']
    via repo.cancel_callback(callback_id, session_id), and returns CANCELLED only after Postgres updates the row.
    """
```

### 4.5 `agent/voice_agent.py`
```python
async def enforce_session_auth(
    tool: BaseTool, args: dict[str, Any], tool_context: ToolContext
) -> dict[str, Any] | None:
    """
    before_tool_callback enforcing session authorization:
    - Blocks cross-user verify_customer_kyc or mismatched book_rm_callback for verified sessions (ACCESS_DENIED_CROSS_USER).
    - For verified book_rm_callback with customer_id=None, mutates args['customer_id'] = verified_customer_id in-place.
    - For unauthenticated book_rm_callback, mutates args in-place (args['customer_id'] = None, prepends '[UNVERIFIED] ' once to args['notes']) and returns None.
    """

def build_agent() -> Agent:
    """Creates google.adk.agents.Agent(name='aarav_bfsi_agent', model=..., instruction=SYSTEM_PROMPT, tools=[...], before_tool_callback=enforce_session_auth)."""

def build_run_config() -> RunConfig:
    """
    Returns RunConfig(
        streaming_mode=StreamingMode.BIDI,
        response_modalities=["AUDIO"],
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
    )
    """
```

## 5. Frontend Audio & UI Architecture (`frontend/`)
1. `frontend/pcm-processor.js`: `AudioWorkletProcessor` downsampling Float32 mic input to 16000 Hz Int16 PCM (~40 ms chunks / 640 samples).
2. `frontend/app.js`: 24 kHz Int16 PCM playback scheduler tracking `activeSources: Set<AudioBufferSourceNode>`. On `{"type": "interrupted"}`, stops all active nodes immediately and resets `nextPlayTime`.
3. `frontend/index.html`: Dark-mode split-screen UI with top Cortex-Lite Summary Bar (`REQ-UI-02`), left Voice Console with seeded caller cards and live `TTFA` badge (`REQ-UI-01`), and right real-time compliance & callback stream.
