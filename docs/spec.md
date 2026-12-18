# Functional & Non-Functional Specification (`spec.md`)

## 1. Overview & Target Persona
Build a local, production-grade proof-of-concept of an inbound **Compliant Hinglish BFSI Voice Agent ("Aarav")** for **FinTrust India**. The system demonstrates sub-second full-duplex voice interaction, mid-sentence Hinglish/English code-switching, deterministic SEBI/RBI compliance enforcement, real-time PII redaction, and live PostgreSQL telemetry.

## 2. Scope & Explicit Non-Goals
### In Scope
- Continuous hands-free Voice Activity Detection (VAD) with natural barge-in (user interruption flushes agent audio playback immediately) plus a manual Mic Mute toggle in the UI.
- Dynamic language register matching across English, Hindi, and Hinglish.
- Three live PostgreSQL-backed ADK tools: KYC lookup, deterministic EMI/SIP calculator, and RM callback scheduler.
- Turn-buffered PII redaction and SEBI compliance auditing persisted to PostgreSQL and streamed to a split-screen UI.

### Out of Scope (Non-Goals)
- PSTN/SIP telephony integration (Twilio/Exotel); audio transport uses browser WebSockets only.
- OAuth/JWT multi-tenant user login; demo uses seeded synthetic customer profiles.
- Executing real financial transactions or payment gateway links.

## 3. Functional Requirements (EARS Notation)

### 3.1 Full-Duplex Audio & Barge-In
- **REQ-AUD-01:** `WHEN` the user starts a call session, `THE SYSTEM SHALL` establish a bidirectional WebSocket (`/ws/call/{session_id}`), stream 16 kHz 16-bit mono PCM microphone frames upstream via `LiveRequestQueue`, and play 24 kHz 16-bit mono PCM response frames downstream.
- **REQ-AUD-02:** `WHEN` the user speaks while the agent is outputting audio (continuous hands-free VAD), `THE SYSTEM SHALL` emit an `interrupted` control event and flush the browser audio playback buffer within 150 ms.
- **REQ-AUD-03:** `WHEN` the user toggles the UI Mute control, `THE SYSTEM SHALL` halt upstream microphone frame transmission without closing the WebSocket or losing session state.

### 3.2 Language Register & Persona
- **REQ-LNG-01:** `WHEN` the caller speaks in English, Hindi, or code-switched Hinglish, `THE SYSTEM SHALL` respond in the matching language register within 1–3 concise spoken sentences free of Markdown or emojis.

### 3.3 KYC Verification & Gating
- **REQ-KYC-01:** `WHEN` a caller asks for account-specific loan eligibility or existing SIP details, `THE SYSTEM SHALL` invoke `verify_customer_kyc(phone)` before disclosing personalized figures.
- **REQ-KYC-02:** `IF` `verify_customer_kyc` returns `kyc_status = "VERIFIED"`, `THEN THE SYSTEM SHALL` disclose the caller's `existing_sip_inr` and `preapproved_loan_inr` from PostgreSQL.
- **REQ-KYC-03:** `IF` `verify_customer_kyc` returns `kyc_status = "PENDING_VIDEO_KYC"` or `"NOT_FOUND"`, `THEN THE SYSTEM SHALL` withhold personalized account limits, explain the pending KYC status, and restrict assistance to generic EMI/SIP projections or booking an RM callback.

### 3.4 Deterministic Financial Calculations & Callback Booking
- **REQ-FIN-01:** `WHEN` a caller requests an EMI or SIP projection, `THE SYSTEM SHALL` execute `calculate_sip_or_loan_plan(product_type, amount_inr, tenure_months)` rather than estimating values in the model, returning exact monthly EMI (at 11.5% p.a.) or illustrative SIP corpus ranges (10%–12% p.a.) paired with a mandatory SEBI market-risk disclosure string.
- **REQ-FIN-02:** `WHEN` a caller confirms a callback time and topic, `THE SYSTEM SHALL` invoke `book_rm_callback(customer_id, topic, preferred_slot, notes)`, persist a PII-redacted record in `callbacks`, and speak the generated `callback_id` reference.

### 3.5 Turn-Buffered PII Redaction & SEBI Compliance Auditing
- **REQ-SEC-01:** `WHILE` user or agent audio transcription chunks stream in during an active turn, `THE SYSTEM SHALL` buffer fragments in volatile memory until `turn_complete` or `interrupted` fires.
- **REQ-SEC-02:** `WHEN` a turn completes or is interrupted, `THE SYSTEM SHALL` run `redact_pii()` across the buffered transcript to mask PAN (`[PAN_REDACTED]`), 12-digit Aadhaar (`[AADHAAR_REDACTED]`), 10-digit Indian mobile numbers (`[PHONE_REDACTED]`), and 9–18 digit account numbers (`[ACCOUNT_REDACTED]`) before inserting into `call_audit_logs`.
- **REQ-SEC-03:** `WHEN` an agent turn contains prohibited return guarantees (e.g., `"guaranteed return"`, `"pakka return"`, `"100% safe return"`), `THE SYSTEM SHALL` tag the audit record with `compliance_status = "VIOLATION_GUARANTEED_RETURN"` and push an immediate alert badge to the UI; otherwise `THE SYSTEM SHALL` tag it `"COMPLIANT"` (or `"PII_MASKED"` when PII was redacted).

### 3.6 Split-Screen "Cortex-Lite" Console UI
- **REQ-UI-01:** `WHEN` a call is active, `THE SYSTEM SHALL` display a left-hand Voice Console (Start/End Call, Mute toggle, live VAD status indicator, seeded test caller quick-reference cards, and live turn `TTFA` ms badge) and a right-hand Live Compliance Stream updating in real time from PostgreSQL.
- **REQ-UI-02:** `WHEN` the page loads or a turn completes, `THE SYSTEM SHALL` update a top Cortex-Lite Summary Bar displaying aggregate session count, average `TTFA` (ms), total barge-ins, and compliance pass rate across stored logs.

### 3.7 Production Telemetry & Latency Percentiles
- **REQ-TEL-01:** `WHEN` a WebSocket call session starts and ends, `THE SYSTEM SHALL` record session lifecycle rollups (`started_at`, `ended_at`, `duration_sec`, `total_turns`, `barge_in_count`, `tool_calls_count`, `compliance_violations`) in `call_sessions`.
- **REQ-TEL-02:** `WHEN` a turn completes or is interrupted, `THE SYSTEM SHALL` measure and persist split latency metrics in `call_audit_logs`: `server_ttfa_ms` (server VAD speech-end to first model PCM frame), `client_ttfa_ms` (browser speech-end to Web Audio playback schedule), `tool_latency_ms` (wall-clock execution time of deterministic ADK tools), and `barge_in_flush_ms` (browser buffer stop latency on `interrupted`).
- **REQ-TEL-03:** `WHEN` `GET /api/metrics/summary` is queried, `THE SYSTEM SHALL` compute rolling `p50_ttfa_ms` and `p95_ttfa_ms` percentiles alongside `avg_ttfa_ms`, `total_sessions`, `total_barge_ins`, and `compliance_pass_rate`, and display them in the Cortex-Lite Summary Bar.

### 3.8 Secure DTMF PIN Auth & Session-Bound Authorization
- **REQ-AUTH-01 (No-LLM PIN Path):** `WHEN` a caller requests account-specific details (`verify_customer_kyc`), `THE SYSTEM SHALL` withhold all customer balances and limits until the caller authenticates via a 4-digit PIN entered on the UI's simulated DTMF keypad (`{"type": "dtmf_pin", "pin": "XXXX"}`), sent directly over WebSocket to FastAPI—never through mic audio, `input_transcription`, or the LLM context.
- **REQ-AUTH-02 (Salted Hashing):** `THE SYSTEM SHALL` store customer PINs exclusively as salted `hashlib.scrypt` hashes in `customers.pin_hash` and verify them in constant time via `hmac.compare_digest`. Plaintext PINs SHALL NEVER be stored, logged, or returned by any tool or API endpoint.
- **REQ-AUTH-03 (Hard 3-Strike Lockout):** `IF` a caller submits 3 consecutive invalid PINs for a customer account, `THEN THE SYSTEM SHALL` persist `locked_until = NOW() + INTERVAL '15 minutes'` in PostgreSQL and deterministically reject further authentication attempts until the lockout expires, restricting the caller to generic calculators or RM callback requests.
- **REQ-AUTH-04 (Session-Bound Cross-User Protection):** `WHEN` a session authenticates a `customer_id`, `THE SYSTEM SHALL` bind `verified_customer_id` and `verified_phone` to server-controlled session state (`ToolContext.state` / backend session dict) and enforce an ADK `before_tool_callback` that blocks any subsequent `verify_customer_kyc` call for a different phone number or `book_rm_callback` call for a different `customer_id` before PostgreSQL is queried.
- **REQ-AUTH-05 (Zero-PIN Audit Hygiene):** `THE SYSTEM SHALL` never persist raw or partial PIN digits in `call_audit_logs`, `callbacks`, server logs, or LLM system notices. Security events SHALL log only non-sensitive metadata (e.g., `PIN_VERIFIED`, `INVALID_PIN`, `LOCKOUT_TRIGGERED`, `CROSS_USER_BLOCKED`).
- **REQ-AUTH-06 (Unverified Callback Isolation):** `WHEN` an unauthenticated session (no `verified_customer_id` in session state) invokes `book_rm_callback`, `THE SYSTEM SHALL` permit the callback request to proceed, force `customer_id = NULL` regardless of any model-supplied ID, and prepend `[UNVERIFIED] ` to `redacted_notes` prior to PostgreSQL persistence so Relationship Managers know the caller was not PIN-verified.

## 4. Non-Functional Requirements & Acceptance Targets
- **NFR-LAT-01 (Latency):** End-to-end Time-to-First-Audio-Byte (`TTFA`) measured from user VAD speech-end to first downstream audio chunk SHALL target **under 800 ms** on standard broadband.
- **NFR-REL-01 (Graceful Cleanup):** WebSocket disconnects MUST cancel upstream/downstream `asyncio` tasks and close `LiveRequestQueue` cleanly without orphaned background coroutines.
- **NFR-SEC-01 (Zero Leak Audit):** Automated `pytest` verification MUST confirm zero raw PAN, Aadhaar, or mobile strings exist in `call_audit_logs` or `callbacks` after simulated leakage turns.
