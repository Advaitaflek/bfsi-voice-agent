# Ordered Implementation Tasks (`docs/tasks.md`)

Execute strictly in slice order. Do NOT start Slice N+1 until Slice N passes its verification gate.

## Slice 1: Infrastructure, Compliance Guardrails & Deterministic Tools
- [x] **T1.1 — Dependencies & Docker Postgres (`requirements.txt`, `docker-compose.yml`, `db/init.sql`)**
  - Implement per `docs/plan.md` §2.
  - Verify: `docker compose up -d` and confirm `customers` table contains 3 seeded rows (`Rohan Kulkarni`, `Priya Nair`, `Amitabh Deshmukh`).
- [x] **T1.2 — PII Redactor & Policy Guard (`compliance/pii_redactor.py`, `compliance/policy_guard.py`)**
  - Implement `redact_pii()` and `evaluate_compliance()` per `docs/plan.md` §4.1–4.2.
  - Write unit tests in `tests/test_pii_redactor.py` and `tests/test_policy_guard.py` covering PAN, spaced/hyphenated Aadhaar, `+91` and 10-digit mobile numbers, 12-digit bank accounts, Hinglish `"pakka return"` violations, and clean text.
  - Verify: `pytest tests/test_pii_redactor.py tests/test_policy_guard.py -v` passes 100%.
- [x] **T1.3 — Async Database Repository & ADK Tools (`db/repository.py`, `agent/tools.py`)**
  - Implement `DatabaseRepository` and `verify_customer_kyc`, `calculate_sip_or_loan_plan`, and `book_rm_callback` per `docs/plan.md` §4.3–4.4.
  - Write tests in `tests/test_tools.py` covering `VERIFIED` vs `PENDING_VIDEO_KYC` gating, exact EMI math, SIP disclosure injection, and PII redaction inside `book_rm_callback` notes.
  - Verify: `pytest -v` passes all suites with zero failures.

## Slice 2: Google ADK Bidirectional Streaming & FastAPI WebSocket Bridge
- [x] **T2.1 — Hinglish BFSI System Prompt & ADK Live Runner (`agent/prompts.py`, `agent/voice_agent.py`)**
  - Write `SYSTEM_PROMPT` enforcing Hinglish/English/Hindi register matching, concise 1–3 sentence spoken turns without Markdown/emojis, strict KYC gating (`REQ-KYC-01..03`), and SEBI return rules (`REQ-FIN-01`).
  - Implement `build_agent()` and `build_run_config()` per `docs/plan.md` §4.5.
- [x] **T2.2 — FastAPI WebSocket Orchestrator & Audit REST API (`server/main.py`)**
  - Implement lifespan startup/shutdown for `DatabaseRepository`, static file mounting at `/`, `GET /api/audit/{session_id}`, `GET /api/metrics/summary`, and `WS /ws/call/{session_id}` per `docs/plan.md` §1 & §3.
  - Implement volatile turn buffers, `TTFA` timer, `interrupted` forwarding, and clean task cancellation on disconnect (`NFR-REL-01`).
  - Verify: Start `uvicorn server.main:app --port 8000` and confirm `GET /api/metrics/summary` returns `200 OK` JSON.

## Slice 3: Split-Screen "Cortex-Lite" Console UI & End-to-End Acceptance Audit
- [x] **T3.1 — Web Audio PCM Capture & Jitter-Buffered Playback (`frontend/pcm-processor.js`, `frontend/app.js`)**
  - Implement 16 kHz mono PCM upstream capture, Mute toggle (`REQ-AUD-03`), 24 kHz playback queue, and immediate buffer flush on `{"type": "interrupted"}` (`REQ-AUD-02`).
- [x] **T3.2 — Split-Screen Enterprise Console (`frontend/index.html`)**
  - Build dark-mode split-screen layout with top Cortex-Lite Summary Bar (`REQ-UI-02`), left Voice Console with seeded caller cards and live `TTFA` badge (`REQ-UI-01`), and right real-time compliance & callback stream.
- [ ] **T3.3 — End-to-End Spec Verification Pass**
  - Verify Call 1 (`9820112233` — Rohan Kulkarni, `VERIFIED`): Hinglish code-switching, mid-sentence barge-in, EMI/SIP tool execution, and `[PHONE_REDACTED]` / `[PAN_REDACTED]` in PostgreSQL.
  - Verify Call 2 (`9819445566` — Priya Nair, `PENDING_VIDEO_KYC`): loan limit disclosure blocked and RM callback persisted in `callbacks`.

## Slice 4: Production Telemetry, Latency Percentiles & Session Rollups
- [x] **T4.1 — PostgreSQL Telemetry Schema, Idempotent Migration & P50/P95 Rollups (`db/init.sql`, `db/repository.py`)**
  - Add `call_sessions` DDL and split latency columns (`server_ttfa_ms`, `client_ttfa_ms`, `tool_latency_ms`, `barge_in_flush_ms`) to `db/init.sql` and run idempotent startup migrations in `DatabaseRepository.connect()`.
  - Implement `upsert_session_start()`, `finalize_session()`, `attach_client_metrics()`, and `PERCENTILE_CONT(0.50)` / `PERCENTILE_CONT(0.95)` in `get_cortex_summary()`.
- [x] **T4.2 — ADK Tool Timing & FastAPI Session/Client Metrics Bridge (`agent/tools.py`, `server/main.py`)**
  - Return `tool_latency_ms` from `verify_customer_kyc`, `calculate_sip_or_loan_plan`, and `book_rm_callback`.
  - Track session start/finalize lifecycle, capture `tool_latency_ms` from tool responses, persist `server_ttfa_ms`, and handle upstream `{"type": "client_metrics", ...}` frames.
- [x] **T4.3 — Browser Client-Perceived TTFA, Barge-In Flush Timing & Cortex-Lite Bar (`frontend/pcm-processor.js`, `frontend/app.js`, `frontend/index.html`)**
  - Track browser speech-end to playback-schedule latency (`client_ttfa_ms`) and buffer flush duration (`barge_in_flush_ms`), send `client_metrics` over WebSocket, and display `P50 / P95 TTFA (ms)` in the Cortex-Lite Summary Bar and per-turn telemetry pills.

## Slice 5: DTMF PIN Auth, Hard Lockout & Session Binding
- [x] **T5.1 — Scrypt PIN Helper & PostgreSQL Auth Migration (`compliance/auth.py`, `db/init.sql`, `db/repository.py`)**
  - Implement `validate_pin_format`, `hash_pin`, `verify_pin`, and `mask_phone` in `compliance/auth.py`.
  - Add `pin_hash`, `failed_auth_attempts`, `locked_until` to `customers` and `'AUTH_BLOCKED'` to `call_audit_logs.compliance_status`, plus idempotent startup migrations and demo PIN backfill in `DatabaseRepository.connect()`.
  - Implement `get_customer_auth_state`, `record_failed_pin_attempt`, `reset_failed_pin_attempts`, and `get_customer_by_id`.
- [x] **T5.2 — Session-Bound ADK Gating, `before_tool_callback` & WebSocket DTMF Handler (`agent/tools.py`, `agent/prompts.py`, `agent/voice_agent.py`, `server/main.py`)**
  - Update `verify_customer_kyc` and `book_rm_callback` with `ToolContext` session-state gating, register `enforce_session_auth` as `before_tool_callback`, and update `SYSTEM_PROMPT` for keypad PIN entry.
  - Handle `{"type": "dtmf_pin", ...}` and `{"type": "dtmf_cancel"}` in `server/main.py` without exposing digits to the LLM or logs, emitting `request_pin`, `pin_result`, and `AUTH_BLOCKED` audit rows.
- [x] **T5.3 — Simulated DTMF Keypad UI & Auth Verification Tests (`frontend/index.html`, `frontend/app.js`, `tests/test_auth.py`)**
  - Add simulated DTMF 4-digit keypad UI with local Web Audio dual-tone beeps, demo PIN hints on caller cards, `AUTH_BLOCKED` badge styling, and update/add `tests/test_tools.py` and `tests/test_auth.py`.
- [x] **T5.4 — Unverified Callback Isolation (`agent/voice_agent.py`, `agent/tools.py`, `agent/prompts.py`, `tests/test_auth.py`)**
  - Force `customer_id = NULL` and prepend `[UNVERIFIED] ` to callback notes for unauthenticated sessions in both `enforce_session_auth` (mutating `args` in-place) and `book_rm_callback` (defense-in-depth), update prompt guidance, and verify via `pytest`.

## Slice 6: Security Audit Hardening, Race Fixes & Documentation Accuracy
- [x] **T6.1 — Single-Use Session Tokens, ADK `delete_session()`, `callbacks.session_id` Scoping & `pending_auth_phone` Sync (`server/main.py`, `db/init.sql`, `db/repository.py`, `agent/tools.py`, `frontend/app.js`)**
  - Mint `session_id` + `session_token` via `POST /api/session`, enforce token checks on `WS /ws/call/{session_id}` and `GET /api/audit/{session_id}`, reject session reuse (`4409`), delete ADK session in `finally`, scope `callbacks` by `session_id`, and keep keypad modal synced on `pending_auth_phone` changes.
- [x] **T6.2 — Off-Loop `scrypt`, `dtmf_pin` Throttle, Non-Dict JSON Guard, Safe `customer_id` Parsing, DB Resilience & Callback Dedupe (`compliance/auth.py`, `db/repository.py`, `server/main.py`, `agent/voice_agent.py`, `agent/tools.py`)**
  - Run `scrypt` off the event loop via `asyncio.to_thread`, only hash missing demo PINs at startup, throttle `dtmf_pin` per WS, guard non-dict WS JSON, safely parse `customer_id` (rejecting booleans/strings), add `command_timeout=10.0` + startup retries + `PostgresError` guards, and deduplicate identical callbacks within 60s per session.
- [x] **T6.3 — `preferred_slot` Redaction, Negation-Aware `policy_guard.py` Expansion & Disconnect Transcript Flush (`agent/tools.py`, `compliance/policy_guard.py`, `server/main.py`)**
  - Redact `preferred_slot` in `book_rm_callback`, expand SEBI return-guarantee regex with negation safety, and flush remaining turn buffers in `finally` on abrupt disconnect.
- [x] **T6.4 — `turn_id`-Correlated `client_metrics` & Barge-In Speech-End Tracking (`db/init.sql`, `db/repository.py`, `server/main.py`, `frontend/app.js`)**
  - Add `call_audit_logs.turn_id`, emit `turn_start` with `turn_id`, buffer early `client_metrics` per `turn_id`, update strictly `WHERE session_id = $1 AND turn_id = $2 AND speaker = 'AGENT'`, and track `pendingBargeInSpeechEndMs` in `frontend/app.js`.
- [x] **T6.5 — Adversarial/Regression Tests & `README.md` Accuracy Sync (`tests/`, `README.md`)**
  - Add Slice 6 unit & integration tests across `test_policy_guard.py`, `test_tools.py`, `test_auth.py`, and `test_telemetry.py`, and sync `README.md` with exact test counts, post-turn compliance semantics, `POST /api/session` auth, and `Known Limitations & Production Roadmap`.

## Slice 7: Deterministic HITL Read-Back Confirmation & Session-Scoped Soft-Cancel
- [x] **T7.1 — `callbacks.status` Migration, Soft-Cancel SQL & Dedupe Filter (`db/init.sql`, `db/repository.py`)**
  - Add `status` (`SCHEDULED` | `CANCELLED`) and `cancelled_at` to `callbacks` with idempotent migration, filter 60s dedupe to `status = 'SCHEDULED'`, include status fields in `get_session_audit`, and implement `cancel_callback(callback_id, session_id)`.
- [x] **T7.2 — HITL Staging Store, Two-Phase `book_rm_callback`, `cancel_rm_callback` & WebSocket Handler (`agent/hitl.py`, `agent/tools.py`, `agent/voice_agent.py`, `agent/prompts.py`, `server/main.py`)**
  - Implement `agent/hitl.py` (`stage_pending_callback`, `peek_pending_callback`, `consume_pending_callback`, `clear_pending_callback`), stage callbacks in `book_rm_callback` returning `CONFIRMATION_REQUIRED`, add `cancel_rm_callback`, handle `callback_confirm` in `server/main.py`, and update `SYSTEM_PROMPT`.
- [x] **T7.3 — HITL Read-Back UI Card, Callback Status Badges, Tests & `README.md` Sync (`frontend/index.html`, `frontend/app.js`, `tests/`, `README.md`)**
  - Add dark-mode HITL Callback Confirmation card with countdown and Confirm/Cancel buttons, render `SCHEDULED`/`CANCELLED` status pills, update `test_tools.py`/`test_auth.py`, add `tests/test_hitl.py`, and sync `README.md`.
