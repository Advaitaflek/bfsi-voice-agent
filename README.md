# Compliant Hinglish BFSI Voice Agent (`Aarav — FinTrust India`)

A full-duplex, low-latency Voice AI prototype engineered for regulated Indian BFSI workflows. Built with **Google ADK** (`Runner.run_live`), **Gemini Live**, **FastAPI WebSockets**, **PostgreSQL 16**, and a zero-build **Web Audio (`AudioWorklet`)** console.

Unlike cascaded `STT → LLM → TTS` pipelines, this system streams raw bidirectional PCM audio directly while isolating all financial math, KYC access control, SEBI compliance checks, and PII redaction inside deterministic, unit-tested Python layers.

---

## Key Capabilities

* **Full-Duplex Hinglish Voice & Instant Barge-In:** Streams 16 kHz mono PCM upstream via `AudioWorklet` and plays 24 kHz PCM downstream through a jitter-buffered queue. Continuous hands-free VAD detects mid-sentence interruptions and flushes browser audio buffers within 150 ms.
* **Dynamic Register Matching:** Mirrors the caller's spoken language seamlessly across English, Hindi, and code-switched Hinglish in concise 1–3 sentence turns free of Markdown or emojis.
* **Strict KYC Gating & Deterministic Tools:** The model never performs mental financial math or direct SQL generation. All actions execute via typed async ADK tools backed by parameterized `asyncpg` queries:
  * `verify_customer_kyc(phone)` — gates account balances and pre-approved loan limits behind `VERIFIED` KYC status.
  * `calculate_sip_or_loan_plan(product_type, amount_inr, tenure_months)` — computes exact reducing-balance EMI (11.5% p.a.) or illustrative SIP corpus ranges (10%–12% p.a.) with mandatory SEBI risk disclosures.
  * `book_rm_callback(customer_id, topic, preferred_slot, notes)` — persists Relationship Manager callbacks with pre-storage PII redaction.
* **Turn-Buffered PII Redaction & SEBI Policy Guard:** Buffers live transcript fragments in volatile RAM until `turn_complete` or `interrupted`, catching split multi-chunk PAN, Aadhaar, mobile, and bank account numbers before anything touches PostgreSQL. Flags prohibited return guarantees (`VIOLATION_GUARANTEED_RETURN`) in real time.
* **Zero-LLM DTMF PIN Authentication & Session-Bound Authorization:** Protects customer account disclosures without ever exposing PIN digits to the voice model:
  * **Simulated DTMF 4-Digit Keypad:** Triggered on `verify_customer_kyc(phone)` via `request_pin`, plays local Web Audio `OscillatorNode` dual-tone beeps (never routed into microphone capture), and submits `{"type": "dtmf_pin", "pin": "XXXX"}` directly over WebSocket to FastAPI—completely bypassing `input_transcription`, `LiveRequestQueue`, and the LLM context.
  * **Salted `scrypt` Hashing:** Stored in `customers.pin_hash` using Python stdlib `hashlib.scrypt` with random 16-byte per-customer salts and verified in constant time via `hmac.compare_digest` (plaintext PINs are never stored, logged, or returned).
  * **Hard 3-Strike Lockout:** Three consecutive invalid attempts atomically set `locked_until = NOW() + INTERVAL '15 minutes'` in PostgreSQL, blocking even valid PINs until expiry and restricting the caller to generic calculators or RM callbacks.
  * **Session-Bound Cross-User Protection:** Binds `verified_customer_id` and `verified_phone` inside ADK `ToolContext.state` (synchronized with server-side session auth state) and enforces `before_tool_callback` (`enforce_session_auth`) to block cross-user `verify_customer_kyc` or mismatched `book_rm_callback` calls (`ACCESS_DENIED_CROSS_USER`) before PostgreSQL is queried.
  * **Zero-PIN Audit Hygiene:** Security events persist only non-sensitive metadata (`COMPLIANT` or `AUTH_BLOCKED`) in `call_audit_logs`—never raw or partial PIN digits.
* **Split-Screen "Cortex-Lite" Console:** Live voice controls, `Session Verified` / `Account Locked` shield badge, and seeded test caller cards paired with a real-time PostgreSQL compliance feed (displaying `COMPLIANT`, `PII_MASKED`, `VIOLATION_GUARANTEED_RETURN`, and `AUTH_BLOCKED` badges plus per-turn `Server TTFA`, `Client TTFA`, `Tool`, and `Flush` telemetry pills), booked callbacks drawer, and aggregate KPI summary bar (`Total Sessions`, `P50 / P95 TTFA` with `Avg`, `Total Barge-Ins`, `Compliance Pass Rate`, where defensive `AUTH_BLOCKED` events count as guardrail passes rather than agent violations).
* **Split End-to-End Telemetry & P50/P95 Latency:** Isolates browser, network, tool, and model inference latencies across every turn:
  * `client_ttfa_ms` (browser speech-end via `AudioWorklet` RMS energy to Web Audio `24 kHz` playback schedule) vs. `server_ttfa_ms` (FastAPI VAD speech-end to first Gemini Live PCM frame) to separate WebSocket/jitter-buffer overhead from model inference time.
  * `tool_latency_ms` (wall-clock execution timing of deterministic ADK tools) and `barge_in_flush_ms` (Web Audio `activeSources` stop latency on `interrupted`).
  * Rolling `P50` and `P95` TTFA percentiles computed natively in PostgreSQL via `PERCENTILE_CONT(0.50)` and `PERCENTILE_CONT(0.95)` alongside session lifecycle rollups in `call_sessions`.

---

## System Architecture

```mermaid
flowchart LR
    subgraph Voice["Full-Duplex Audio Stream (Gemini Live)"]
        A[Browser Mic 48kHz] -->|AudioWorklet 16kHz PCM| B[FastAPI WS /ws/call/session_id]
        E[Browser Web Audio Playback] -->|WS JSON client_metrics| B
        B -->|Upstream Task| C[ADK LiveRequestQueue]
        C --> D[ADK Runner.run_live / Gemini Live]
        D -->|24kHz PCM + Interrupted Event| B
        B -->|Jitter Buffer + Flush| E
        D -->|Function Call| CB[before_tool_callback: enforce_session_auth]
        CB -->|Session Bound Check| F[agent/tools.py]
        D -->|Input/Output Transcriptions| H[Volatile Turn Buffer]
        H -->|On turn_complete / interrupted| I[redact_pii + policy_guard]
        I -->|JSON audit_update| J[Cortex-Lite UI Panel]
    end

    subgraph Auth["Zero-LLM DTMF Auth Path"]
        K[Browser DTMF Keypad] -->|WS JSON dtmf_pin| L[FastAPI Auth Handler]
        L --> M[compliance/auth.py scrypt]
        L -->|Bind verified_customer_id| N[ToolContext.state]
        N -.-> CB
    end

    L -->|Verify Hash & 3-Strike Lockout| G[(PostgreSQL 16: customers, callbacks, call_audit_logs, call_sessions)]
    F -->|asyncpg Parameterized SQL| G
    I -->|Zero-Leak Audit Log + Session Rollup| G
    L -->|Zero-PIN Security Event| G
```

### Layer Breakdown
1. **Audio Transport & DTMF Auth Bridge (`frontend/` ↔ `server/main.py`):** Full-duplex WebSocket carrying binary PCM frames alongside JSON telemetry/control events (`mute`, `client_metrics`, `interrupted`, `metrics`, `audit_update`) and isolated DTMF auth messages (`request_pin`, `dtmf_pin`, `dtmf_cancel`, `pin_result`).
2. **Bidirectional Orchestrator (`agent/voice_agent.py`):** Google ADK `Runner.run_live()` with `StreamingMode.BIDI`, `before_tool_callback=enforce_session_auth`, and dual concurrent `asyncio` loops (`upstream` and `downstream`) with clean disconnect cancellation.
3. **Deterministic Action, Auth & Compliance Plane (`compliance/`, `agent/tools.py`, `db/`):** Salted `scrypt` PIN verification, strict regex PII redaction (`PAN` → `AADHAAR` → `PHONE` → `ACCOUNT`), SEBI return-promise detection, and async PostgreSQL persistence.
4. **Telemetry & Audit Store (`PostgreSQL 16`):** Four relational tables (`customers` enriched with `pin_hash`, `failed_auth_attempts`, `locked_until`; `callbacks`; `call_audit_logs` with `compliance_status` permitting `'AUTH_BLOCKED'`; and `call_sessions`) powering live compliance inspection, lockout enforcement, and P50/P95 KPIs.

---

## Telemetry & Latency Pipeline

| Signal | Where Captured | What It Measures & Isolates |
|---|---|---|
| `server_ttfa_ms` | `server/main.py` (`upstream` RMS `> 500` / `input_transcription` → `downstream` first PCM chunk) | Gemini Live model inference + ADK streaming time from server-observed speech-end to first downstream audio frame. |
| `client_ttfa_ms` | `frontend/app.js` (`pcm-processor.js` RMS `> 500` → `schedulePlayback` first `24 kHz` buffer) | End-to-end user-perceived turn latency; `client_ttfa_ms - server_ttfa_ms` isolates WebSocket transit + browser jitter-buffer overhead. |
| `tool_latency_ms` | `agent/tools.py` (`time.perf_counter()` around `verify_customer_kyc`, `calculate_sip_or_loan_plan`, `book_rm_callback`) | Wall-clock deterministic Python + PostgreSQL execution time inside an agent turn. |
| `barge_in_flush_ms` | `frontend/app.js` (`flushPlayback()` on `{"type": "interrupted"}`) | Browser Web Audio `AudioBufferSourceNode` cancellation time during caller barge-in. |

### Relational Telemetry Schema
* **`call_sessions` (Session Lifecycle Rollups):** Tracks `session_id`, `started_at`, `ended_at`, `duration_sec`, `total_turns`, `barge_in_count`, `tool_calls_count`, and `compliance_violations` (upserted on WebSocket connect and finalized on disconnect).
* **`call_audit_logs` (Enriched Turn Audit Logs):** Stores `log_id`, `session_id`, `speaker`, `raw_redacted_text`, `pii_detected_types`, `compliance_status`, `ttfa_ms`, `server_ttfa_ms`, `client_ttfa_ms`, `tool_latency_ms`, `barge_in_flush_ms`, `is_barge_in`, `tool_called`, and `created_at`. Rolling `p50_ttfa_ms` and `p95_ttfa_ms` are computed via PostgreSQL `PERCENTILE_CONT(0.50)` / `PERCENTILE_CONT(0.95)` over `COALESCE(client_ttfa_ms, server_ttfa_ms, ttfa_ms)`.

---

## Security Boundaries & Production Roadmap

| Capability | Implemented Today (Slices 1–5) | Production Hardening Next |
|---|---|---|
| **Caller Authentication** | Zero-LLM simulated DTMF 4-digit keypad, salted `hashlib.scrypt` hashes in `customers.pin_hash`, constant-time `hmac.compare_digest`, and 3-strike 15-minute `locked_until` lockout. | Short-lived SMS/WhatsApp OTP verification or continuous voice biometrics replacing static 4-digit PINs. |
| **Session & Tool Authorization** | Session memory isolation (`InMemorySessionService` + per-session state), KYC status data hiding (`PENDING_VIDEO_KYC`), and `enforce_session_auth` (`before_tool_callback`) blocking cross-user `verify_customer_kyc` and mismatched `book_rm_callback` calls (`ACCESS_DENIED_CROSS_USER`) once verified. *(Unverified sessions accept `customer_id` as passed to `book_rm_callback`, normally `NULL` for generic callbacks.)* | Force `customer_id = NULL` on unverified `book_rm_callback` calls and add JWT/session authentication on `WS /ws/call/{session_id}` and `GET /api/audit/{session_id}`. |
| **Privacy & Regulatory Guardrails** | Turn-buffered regex PII redaction (`PAN`, `AADHAAR`, `PHONE`, `ACCOUNT`), SEBI return-guarantee policy guard (`VIOLATION_GUARANTEED_RETURN`), and zero-PIN audit logs (`AUTH_BLOCKED` / `COMPLIANT`). | Spoken-word and NER entity PII detection (e.g., Hindi/English number-word transcription masking) beyond structured regexes. |

---

## Spec-Driven Development (SDD) Workflow

This repository was built using **Iterative Spec-Driven Development** rather than ad-hoc prompting. All requirements, schemas, and contracts were version-controlled before implementation began:

1. **`docs/constitution.md`** — Project-wide engineering constraints (async I/O, parameterized SQL, zero unmasked PII on disk, `pytest` gates).
2. **`docs/spec.md`** — Functional requirements written in **EARS notation** (`WHEN ... THE SYSTEM SHALL ...`), explicit non-goals, and latency/security NFRs.
3. **`docs/plan.md`** — Locked PostgreSQL DDL, WebSocket binary/JSON contracts, and Python function signatures.
4. **`docs/tasks.md`** — Executed across five verified vertical slices:
   * **Slice 1:** Docker PostgreSQL, PII Redactor, SEBI Policy Guard, and ADK Tools (24 initial unit & integration tests).
   * **Slice 2:** ADK `run_live()` runner, FastAPI WebSocket bridge, and REST audit endpoints.
   * **Slice 3:** `AudioWorklet` PCM pipeline and Cortex-Lite split-screen console.
   * **Slice 4:** Split latency telemetry (`client_ttfa_ms`, `server_ttfa_ms`, `tool_latency_ms`, `barge_in_flush_ms`), `call_sessions` lifecycle rollups, and PostgreSQL `PERCENTILE_CONT` P50/P95 summary bar.
   * **Slice 5:** Zero-LLM DTMF PIN keypad (`compliance/auth.py` salted `scrypt`), 3-strike 15-minute lockout, session-bound `before_tool_callback` (`enforce_session_auth`), and `tests/test_auth.py` (**32/32 `pytest` tests passing**).

---

## Project Structure

```text
bfsi-voice-agent/
├── docs/                       # SDD artifacts (constitution, spec, plan, tasks)
├── db/
│   ├── init.sql                # PostgreSQL DDL + 3 seeded BFSI customer profiles
│   └── repository.py           # Async asyncpg pool and parameterized queries
├── compliance/
│   ├── auth.py                 # Salted scrypt PIN hashing, constant-time verify & session auth store
│   ├── pii_redactor.py         # Deterministic PAN, Aadhaar, Phone, Account masking
│   └── policy_guard.py         # SEBI/RBI return-guarantee violation detector
├── agent/
│   ├── prompts.py              # Hinglish BFSI persona & voice hygiene rules
│   ├── tools.py                # ADK tools (KYC, EMI/SIP math, RM callback)
│   └── voice_agent.py          # ADK Agent, Runner, BIDI RunConfig & enforce_session_auth
├── server/
│   └── main.py                 # FastAPI WebSocket bridge, DTMF auth handler & audit REST API
├── frontend/
│   ├── index.html              # Split-screen Cortex-Lite console & DTMF keypad
│   ├── app.js                  # WS client, 24kHz playback scheduler, barge-in flush & DTMF tones
│   └── pcm-processor.js        # AudioWorklet 48kHz -> 16kHz Int16 PCM downsampler
├── tests/                      # 32 unit & integration tests (pytest + pytest-asyncio)
│   ├── test_auth.py            # Slice 5 scrypt, 3-strike lockout & cross-user callback tests
│   ├── test_pii_redactor.py
│   ├── test_policy_guard.py
│   ├── test_telemetry.py       # Slice 4 session rollups, client metrics & P50/P95 tests
│   └── test_tools.py
├── docker-compose.yml          # PostgreSQL 16 container (host port 5433)
└── requirements.txt
```

---

## Local Setup & Run

### Prerequisites
* Python 3.10+
* Docker Desktop
* Gemini API Key (Google AI Studio — works on Free Tier with `gemini-3.8-live`)

### 1. Configure Environment
```powershell
Copy-Item .env.example .env
```
Open `.env` and set your `GOOGLE_API_KEY`. Default database connection uses host port `5433` to avoid colliding with local PostgreSQL installations:
```env
GOOGLE_GENAI_USE_VERTEXAI=FALSE
GOOGLE_API_KEY=your_gemini_api_key_here
GEMINI_LIVE_MODEL=gemini-3.8-live
DATABASE_URL=postgresql://bfsi_user:bfsi_pass@localhost:5433/bfsi_voice
```

### 2. Start PostgreSQL & Install Dependencies
```powershell
docker compose up -d
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```

### 3. Run Verification Suite
```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

### 4. Launch the Voice Console
```powershell
.\.venv\Scripts\uvicorn.exe server.main:app --reload --port 8000
```
Open **`http://localhost:8000`** in Chrome or Edge (headphones recommended to prevent acoustic echo).

---

## Seeded Test Personas

| Caller | Phone | Demo PIN | KYC Status | Expected Behavior |
|---|---|---|---|---|
| **Rohan Kulkarni** | `9820112233` | `1408` | `VERIFIED` | Unlocks SIP (`₹15,000`) & pre-approved loan (`₹6,50,000`) after keypad PIN verification |
| **Priya Nair** | `9819445566` | `2509` | `PENDING_VIDEO_KYC` | Blocks account limits even after valid PIN; restricts to generic calculators & RM callbacks |
| **Amitabh Deshmukh** | `9765001122` | `3610` | `VERIFIED` | Unlocks SIP (`₹25,000`) & pre-approved loan (`₹12,00,000`) after keypad PIN verification |

To reset failed PIN attempts and 15-minute lockouts after testing the 3-strike lockout:
```powershell
docker compose exec -T db psql -U bfsi_user -d bfsi_voice -c "UPDATE customers SET failed_auth_attempts = 0, locked_until = NULL;"
```
