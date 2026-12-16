# Project Constitution: Compliant Hinglish BFSI Voice Agent

## 1. Engineering Principles
- **Spec-First Execution:** No application code shall be written or modified unless traced to a requirement in `spec.md` and an interface contract in `plan.md`.
- **Deterministic Business & Compliance Logic:** The LLM handles natural Hinglish conversation and intent routing only. All financial math (EMI/SIP), KYC lookups, PII masking, and regulatory flags MUST execute in deterministic, unit-tested Python code.
- **Data Privacy by Design:** Raw unmasked PII (PAN, Aadhaar, mobile numbers, bank account numbers) may exist solely in volatile RAM during an active turn and MUST be redacted prior to PostgreSQL persistence or client audit broadcast.

## 2. Tech Stack & Coding Standards
- **Runtime & Language:** Python 3.11+ with strict type annotations (`typing` / `pydantic` v2) and `async`/`await` across all I/O boundaries (WebSockets, Gemini Live streaming, PostgreSQL).
- **Agent Framework:** Google ADK (`google-adk`) using `Runner.run_live()` and `LiveRequestQueue` over `StreamingMode.BIDI`.
- **Database:** PostgreSQL 16 accessed via `asyncpg` connection pooling with parameterized SQL queries only (no string interpolation).
- **Frontend:** Zero-build Vanilla HTML5, CSS3, and ES2022 JavaScript using the browser `AudioWorklet` API (16 kHz mono PCM input, 24 kHz mono PCM output).

## 3. Quality & Verification Gates
- **Unit Test Coverage:** `compliance/pii_redactor.py`, `compliance/policy_guard.py`, and `agent/tools.py` require `pytest` suites covering valid, malformed, and boundary inputs before WebSocket integration begins.
- **Voice Output Hygiene:** Agent system instructions and post-processing must prevent Markdown formatting, bullet lists, asterisks, or emojis in spoken responses.
