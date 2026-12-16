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
* **Split-Screen "Cortex-Lite" Console:** Live voice controls and seeded test caller cards paired with a real-time PostgreSQL compliance feed (displaying per-turn `Server TTFA`, `Client TTFA`, `Tool`, and `Flush` telemetry pills), booked callbacks drawer, and aggregate KPI summary bar (`Total Sessions`, `P50 / P95 TTFA` with `Avg`, `Total Barge-Ins`, `Compliance Pass Rate`).
* **Split End-to-End Telemetry & P50/P95 Latency:** Isolates browser, network, tool, and model inference latencies across every turn:
  * `client_ttfa_ms` (browser speech-end via `AudioWorklet` RMS energy to Web Audio `24 kHz` playback schedule) vs. `server_ttfa_ms` (FastAPI VAD speech-end to first Gemini Live PCM frame) to separate WebSocket/jitter-buffer overhead from model inference time.
  * `tool_latency_ms` (wall-clock execution timing of deterministic ADK tools) and `barge_in_flush_ms` (Web Audio `activeSources` stop latency on `interrupted`).
  * Rolling `P50` and `P95` TTFA percentiles computed natively in PostgreSQL via `PERCENTILE_CONT(0.50)` and `PERCENTILE_CONT(0.95)` alongside session lifecycle rollups in `call_sessions`.

---

## System Architecture

```mermaid
flowchart LR
    A[Browser Mic 48kHz] -->|AudioWorklet 16kHz PCM| B[FastAPI WS /ws/call/session_id]
    E[Browser Web Audio Playback] -->|WS JSON client_metrics| B
    B -->|Upstream Task| C[ADK LiveRequestQueue]
    C --> D[ADK Runner.run_live / Gemini Live]
    D -->|24kHz PCM + Interrupted Event| B
    B -->|Jitter Buffer + Flush| E
    D -->|Typed Function Calls| F[agent/tools.py]
    F -->|asyncpg Parameterized SQL| G[(PostgreSQL 16: customers, callbacks, call_audit_logs, call_sessions)]
    D -->|Input/Output Transcriptions| H[Volatile Turn Buffer]
    H -->|On turn_complete / interrupted| I[redact_pii + policy_guard]
    I -->|Zero-Leak Audit Log + Session Rollup| G
    I -->|JSON audit_update| J[Cortex-Lite UI Panel]
```

### Layer Breakdown
1. **Audio Transport (`frontend/` ↔ `server/main.py`):** Full-duplex WebSocket carrying binary PCM frames alongside JSON control and telemetry events (`mute`, `client_metrics`, `interrupted`, `metrics`, `audit_update`).
2. **Bidirectional Orchestrator (`agent/voice_agent.py`):** Google ADK `Runner.run_live()` with `StreamingMode.BIDI` and dual concurrent `asyncio` loops (`upstream` and `downstream`) with clean disconnect cancellation.
3. **Deterministic Action & Compliance Plane (`compliance/`, `agent/tools.py`, `db/`):** Strict regex redaction in specificity order (`PAN` → `AADHAAR` → `PHONE` → `ACCOUNT`), SEBI return-promise detection, and async PostgreSQL persistence.
4. **Telemetry & Audit Store (`PostgreSQL 16`):** Four relational tables (`customers`, `callbacks`, `call_audit_logs`, `call_sessions`) storing turn-level compliance & split latency logs (`call_audit_logs`) alongside finalized session-level rollups (`call_sessions`) to power live compliance inspection and P50/P95 KPIs.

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

## Spec-Driven Development (SDD) Workflow

This repository was built using **Iterative Spec-Driven Development** rather than ad-hoc prompting. All requirements, schemas, and contracts were version-controlled before implementation began:

1. **`docs/constitution.md`** — Project-wide engineering constraints (async I/O, parameterized SQL, zero unmasked PII on disk, `pytest` gates).
2. **`docs/spec.md`** — Functional requirements written in **EARS notation** (`WHEN ... THE SYSTEM SHALL ...`), explicit non-goals, and latency/security NFRs.
3. **`docs/plan.md`** — Locked PostgreSQL DDL, WebSocket binary/JSON contracts, and Python function signatures.
4. **`docs/tasks.md`** — Executed across four verified vertical slices:
   * **Slice 1:** Docker PostgreSQL, PII Redactor, SEBI Policy Guard, and ADK Tools (24 initial unit & integration tests).
   * **Slice 2:** ADK `run_live()` runner, FastAPI WebSocket bridge, and REST audit endpoints.
   * **Slice 3:** `AudioWorklet` PCM pipeline and Cortex-Lite split-screen console.
   * **Slice 4:** Split latency telemetry (`client_ttfa_ms`, `server_ttfa_ms`, `tool_latency_ms`, `barge_in_flush_ms`), `call_sessions` lifecycle rollups, and PostgreSQL `PERCENTILE_CONT` P50/P95 summary bar (**27/27 `pytest` tests passing**).

---

## Project Structure

```text
bfsi-voice-agent/
├── docs/                       # SDD artifacts (constitution, spec, plan, tasks)
├── db/
│   ├── init.sql                # PostgreSQL DDL + 3 seeded BFSI customer profiles
│   └── repository.py           # Async asyncpg pool and parameterized queries
├── compliance/
│   ├── pii_redactor.py         # Deterministic PAN, Aadhaar, Phone, Account masking
│   └── policy_guard.py         # SEBI/RBI return-guarantee violation detector
├── agent/
│   ├── prompts.py              # Hinglish BFSI persona & voice hygiene rules
│   ├── tools.py                # ADK tools (KYC, EMI/SIP math, RM callback)
│   └── voice_agent.py          # ADK Agent, Runner, and BIDI RunConfig
├── server/
│   └── main.py                 # FastAPI WebSocket bridge & audit REST API
├── frontend/
│   ├── index.html              # Split-screen Cortex-Lite console
│   ├── app.js                  # WS client, 24kHz playback scheduler, barge-in flush
│   └── pcm-processor.js        # AudioWorklet 48kHz -> 16kHz Int16 PCM downsampler
├── tests/                      # 27 unit & integration tests (pytest + pytest-asyncio)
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

| Caller | Phone | KYC Status | Expected Behavior |
|---|---|---|---|
| **Rohan Kulkarni** | `9820112233` | `VERIFIED` | Unlocks SIP (`₹15,000`) & pre-approved loan (`₹6,50,000`) |
| **Priya Nair** | `9819445566` | `PENDING_VIDEO_KYC` | Blocks account limits; restricts to generic calculators & RM callbacks |
| **Amitabh Deshmukh** | `9765001122` | `VERIFIED` | Unlocks SIP (`₹25,000`) & pre-approved loan (`₹12,00,000`) |
