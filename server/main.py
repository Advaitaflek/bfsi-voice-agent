from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hmac
import json
import logging
import math
import os
from pathlib import Path
import secrets
import time
from typing import Any
import uuid

import asyncpg
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from google.adk.agents import LiveRequestQueue
from google.adk.events import Event, EventActions
from google.genai import types

from agent.hitl import clear_pending_callback, consume_pending_callback
from agent.voice_agent import APP_NAME, build_run_config, build_runner, session_service
from compliance.auth import (
    clear_session_auth_state,
    get_session_auth_state,
    update_session_auth_state,
    validate_pin_format,
    verify_pin,
)
from compliance.pii_redactor import redact_pii
from compliance.policy_guard import evaluate_compliance
from db.repository import repo

logger = logging.getLogger(__name__)

DEFAULT_DATABASE_URL = "postgresql://bfsi_user:bfsi_pass@localhost:5433/bfsi_voice"
FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
SPEECH_RMS_THRESHOLD = 500.0
SESSION_TTL_SEC = 7200.0
PIN_MIN_INTERVAL_SEC = 0.5
PIN_WINDOW_SEC = 10.0
PIN_WINDOW_MAX_ATTEMPTS = 5

# Server-issued single-use session registry:
# session_id -> {"token": str, "state": "created"|"active"|"closed", "created_at": float, "closed_at": float|None}
_SESSION_REGISTRY: dict[str, dict[str, Any]] = {}


def _prune_session_registry(now_ts: float) -> None:
    stale_ids = [
        sid
        for sid, meta in _SESSION_REGISTRY.items()
        if (meta["state"] == "closed" and (now_ts - float(meta.get("closed_at") or meta["created_at"])) > SESSION_TTL_SEC)
        or (meta["state"] == "created" and (now_ts - float(meta["created_at"])) > SESSION_TTL_SEC)
    ]
    for sid in stale_ids:
        _SESSION_REGISTRY.pop(sid, None)


def _verify_session_token(session_id: str, token: str | None) -> dict[str, Any] | None:
    entry = _SESSION_REGISTRY.get(session_id)
    if entry is None or not token:
        return None
    if not hmac.compare_digest(str(token), str(entry["token"])):
        return None
    return entry


def _pcm16_rms(chunk: bytes) -> float:
    """Compute RMS energy of 16-bit signed little-endian mono PCM audio."""
    sample_count = len(chunk) // 2
    if sample_count == 0:
        return 0.0
    samples = memoryview(chunk)[: sample_count * 2].cast("h")
    mean_square = sum(sample * sample for sample in samples) / sample_count
    return math.sqrt(mean_square)


def _append_transcription(buf: list[str], transcription: Any) -> bool:
    """Update a volatile transcript buffer, deduplicating partials and replacing on finished."""
    text = getattr(transcription, "text", None)
    if not text:
        return False
    if getattr(transcription, "finished", False):
        buf[:] = [text]
        return True
    if buf and buf[-1] == text:
        return False
    buf.append(text)
    return True


def _to_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def _unwrap_tool_response(fn_response: Any) -> dict[str, Any] | None:
    payload = getattr(fn_response, "response", None)
    if not isinstance(payload, dict):
        return None
    nested = payload.get("result")
    if isinstance(nested, dict):
        return nested
    return payload


def _extract_tool_latency_ms(fn_response: Any) -> int | None:
    unwrapped = _unwrap_tool_response(fn_response)
    if unwrapped is None:
        return None
    return _to_optional_int(unwrapped.get("tool_latency_ms"))


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Connect and disconnect the shared asyncpg database pool."""
    load_dotenv()
    dsn = os.getenv("DATABASE_URL", DEFAULT_DATABASE_URL)
    await repo.connect(dsn)
    try:
        yield
    finally:
        await repo.close()


app = FastAPI(title="FinTrust India BFSI Voice Agent", lifespan=lifespan)


@app.post("/api/session", status_code=201)
async def create_session() -> dict[str, str]:
    """Mint a single-use server-generated session_id and session_token."""
    now_ts = time.time()
    _prune_session_registry(now_ts)
    session_id = uuid.uuid4().hex
    session_token = secrets.token_urlsafe(32)
    _SESSION_REGISTRY[session_id] = {
        "token": session_token,
        "state": "created",
        "created_at": now_ts,
        "closed_at": None,
    }
    return {"session_id": session_id, "session_token": session_token}


@app.get("/api/audit/{session_id}")
async def get_session_audit(
    session_id: str,
    x_session_token: str | None = Header(default=None, alias="X-Session-Token"),
    token: str | None = Query(default=None),
) -> dict[str, Any]:
    """Return session-scoped audit logs and callbacks after token verification."""
    provided_token = x_session_token or token
    if _verify_session_token(session_id, provided_token) is None:
        raise HTTPException(status_code=401, detail="Invalid or missing session token.")
    try:
        return await repo.get_session_audit(session_id)
    except (asyncpg.PostgresError, RuntimeError) as exc:
        logger.warning("get_session_audit DB error: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Database temporarily unavailable.")


@app.get("/api/metrics/summary")
async def get_metrics_summary() -> dict[str, Any]:
    """Return aggregate Cortex-Lite telemetry metrics across stored call logs."""
    try:
        return await repo.get_cortex_summary()
    except (asyncpg.PostgresError, RuntimeError) as exc:
        logger.warning("get_metrics_summary DB error: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Database temporarily unavailable.")


@app.websocket("/ws/call/{session_id}")
async def call_websocket(websocket: WebSocket, session_id: str) -> None:
    """Full-duplex audio and telemetry WebSocket bridge to Google ADK Live."""
    token = websocket.query_params.get("token")
    entry = _verify_session_token(session_id, token)
    if entry is None:
        await websocket.accept()
        await websocket.close(code=4401, reason="Invalid or missing session token")
        return

    if entry["state"] != "created":
        await websocket.accept()
        await websocket.close(code=4409, reason="Session already active or closed")
        return

    entry["state"] = "active"
    await websocket.accept()

    try:
        await repo.upsert_session_start(session_id)
    except (asyncpg.PostgresError, RuntimeError) as exc:
        logger.warning("upsert_session_start DB error: %s", type(exc).__name__)

    user_id = f"caller_{session_id}"
    existing_session = await session_service.get_session(
        app_name=APP_NAME,
        user_id=user_id,
        session_id=session_id,
    )
    if existing_session is None:
        await session_service.create_session(
            app_name=APP_NAME,
            user_id=user_id,
            session_id=session_id,
            state={"session_id": session_id},
        )

    live_request_queue = LiveRequestQueue()
    runner = build_runner()
    run_config = build_run_config()

    # Volatile per-session RAM state (redacted before PostgreSQL persistence)
    user_transcript_buf: list[str] = []
    agent_transcript_buf: list[str] = []
    pending_tools: list[str] = []
    pending_tool_latencies: list[int] = []
    seen_response_ids: set[str] = set()
    muted = False
    agent_speaking = False
    last_user_speech_ts: float | None = None
    ttfa_recorded = False
    current_turn_ttfa_ms: int | None = None
    current_turn_id = 0
    active_agent_turn_id: int | None = None
    flushing_agent_turn_id: int | None = None
    pending_client_metrics: dict[int, dict[str, int | None]] = {}
    pin_attempt_timestamps: deque[float] = deque()
    last_pin_attempt_ts: float | None = None

    async def safe_send_json(payload: dict[str, Any]) -> None:
        try:
            await websocket.send_json(payload)
        except (WebSocketDisconnect, RuntimeError):
            pass

    async def log_system_security_event(
        text: str, compliance_status: str = "COMPLIANT"
    ) -> None:
        try:
            row = await repo.insert_audit_log(
                session_id=session_id,
                speaker="SYSTEM",
                raw_redacted_text=text,
                pii_detected_types=[],
                compliance_status=compliance_status,
                ttfa_ms=None,
                is_barge_in=False,
                tool_called=None,
            )
            await safe_send_json({"type": "audit_update", "log": row})
        except (asyncpg.PostgresError, RuntimeError) as exc:
            logger.warning("log_system_security_event DB error: %s", type(exc).__name__)

    async def sync_adk_session_state(state_delta: dict[str, Any]) -> None:
        current_session = await session_service.get_session(
            app_name=APP_NAME,
            user_id=user_id,
            session_id=session_id,
        )
        if current_session is not None:
            await session_service.append_event(
                session=current_session,
                event=Event(
                    invocation_id=f"auth_{int(time.time() * 1000)}",
                    author="system",
                    actions=EventActions(state_delta=state_delta),
                ),
            )

    def send_llm_system_notice(notice_text: str) -> None:
        live_request_queue.send_content(
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=notice_text)],
            )
        )

    async def handle_tool_response(fn_response: Any) -> None:
        resp_id = getattr(fn_response, "id", None)
        if resp_id:
            if resp_id in seen_response_ids:
                return
            seen_response_ids.add(resp_id)

        latency_ms = _extract_tool_latency_ms(fn_response)
        if latency_ms is not None:
            pending_tool_latencies.append(latency_ms)

        payload = _unwrap_tool_response(fn_response)
        if payload is None:
            return

        status = payload.get("status")
        if status == "PIN_REQUIRED":
            await safe_send_json(
                {
                    "type": "request_pin",
                    "masked_phone": payload.get("masked_phone"),
                    "full_name": payload.get("full_name"),
                    "attempts_remaining": payload.get("attempts_remaining", 3),
                }
            )
        elif status == "CONFIRMATION_REQUIRED":
            await safe_send_json(
                {
                    "type": "confirm_callback",
                    "confirmation_id": payload.get("confirmation_id"),
                    "topic": payload.get("topic"),
                    "preferred_slot": payload.get("preferred_slot"),
                    "verification_state": payload.get("verification_state"),
                    "expires_in_sec": payload.get("expires_in_sec", 120),
                }
            )
        elif status == "ACCESS_DENIED_CROSS_USER":
            update_session_auth_state(session_id, pending_security_event=None)
            await log_system_security_event(
                "[AUTH] Cross-account access blocked for verified session (CROSS_USER_BLOCKED).",
                compliance_status="AUTH_BLOCKED",
            )
        elif status == "ACCOUNT_LOCKED":
            await log_system_security_event(
                "[AUTH] Account temporarily locked due to failed PIN attempts (LOCKED).",
                compliance_status="AUTH_BLOCKED",
            )

    def _is_pin_rate_limited() -> bool:
        nonlocal last_pin_attempt_ts
        now_mono = time.monotonic()
        if (
            last_pin_attempt_ts is not None
            and (now_mono - last_pin_attempt_ts) < PIN_MIN_INTERVAL_SEC
        ):
            return True
        while pin_attempt_timestamps and (now_mono - pin_attempt_timestamps[0]) > PIN_WINDOW_SEC:
            pin_attempt_timestamps.popleft()
        if len(pin_attempt_timestamps) >= PIN_WINDOW_MAX_ATTEMPTS:
            return True
        last_pin_attempt_ts = now_mono
        pin_attempt_timestamps.append(now_mono)
        return False

    async def handle_dtmf_pin(raw_pin: Any) -> None:
        if _is_pin_rate_limited():
            await safe_send_json(
                {
                    "type": "pin_result",
                    "status": "RATE_LIMITED",
                    "attempts_remaining": None,
                    "locked_until": None,
                    "kyc_status": None,
                    "full_name": None,
                }
            )
            return

        pin = str(raw_pin or "")
        pending_phone = get_session_auth_state(session_id).get("pending_auth_phone")
        if not pending_phone:
            adk_sess = await session_service.get_session(
                app_name=APP_NAME, user_id=user_id, session_id=session_id
            )
            if adk_sess is not None:
                pending_phone = adk_sess.state.get("pending_auth_phone")

        if not pending_phone or not validate_pin_format(pin):
            await safe_send_json(
                {
                    "type": "pin_result",
                    "status": "INVALID_PIN",
                    "attempts_remaining": None,
                    "locked_until": None,
                    "kyc_status": None,
                    "full_name": None,
                }
            )
            return

        try:
            auth_state = await repo.get_customer_auth_state(str(pending_phone))
        except (asyncpg.PostgresError, RuntimeError) as exc:
            logger.warning("handle_dtmf_pin auth lookup error: %s", type(exc).__name__)
            await safe_send_json(
                {
                    "type": "pin_result",
                    "status": "SERVICE_UNAVAILABLE",
                    "attempts_remaining": None,
                    "locked_until": None,
                    "kyc_status": None,
                    "full_name": None,
                }
            )
            return

        if auth_state is None:
            await safe_send_json(
                {
                    "type": "pin_result",
                    "status": "INVALID_PIN",
                    "attempts_remaining": None,
                    "locked_until": None,
                    "kyc_status": None,
                    "full_name": None,
                }
            )
            return

        customer_id = int(auth_state["customer_id"])
        locked_until = auth_state.get("locked_until")
        now_utc = datetime.now(timezone.utc)

        if locked_until is not None and locked_until > now_utc:
            await log_system_security_event(
                "[AUTH] Rejected keypad PIN attempt during active 15-minute lockout (LOCKED).",
                compliance_status="AUTH_BLOCKED",
            )
            await safe_send_json(
                {
                    "type": "pin_result",
                    "status": "LOCKED",
                    "attempts_remaining": 0,
                    "locked_until": locked_until.isoformat(),
                    "kyc_status": auth_state["kyc_status"],
                    "full_name": auth_state["full_name"],
                }
            )
            send_llm_system_notice(
                "[SYSTEM_AUTH_NOTICE] Caller PIN attempt rejected because the account is temporarily "
                "locked for 15 minutes. Politely inform the caller and offer generic EMI or SIP "
                "calculators or an RM callback."
            )
            return

        try:
            if locked_until is not None and locked_until <= now_utc:
                await repo.reset_failed_pin_attempts(customer_id)

            pin_ok = await asyncio.to_thread(
                verify_pin, pin, auth_state.get("pin_hash") or ""
            )

            if not pin_ok:
                attempt_res = await repo.record_failed_pin_attempt(customer_id)
                if attempt_res["locked"]:
                    pin_status = "LOCKED"
                    audit_msg = (
                        "[AUTH] Account locked for 15 minutes after 3 consecutive invalid "
                        "keypad PIN attempts (LOCKOUT_TRIGGERED)."
                    )
                    llm_msg = (
                        "[SYSTEM_AUTH_NOTICE] Caller entered 3 consecutive invalid PINs and the "
                        "account is now locked for 15 minutes. Politely inform the caller and offer "
                        "generic EMI or SIP calculators or an RM callback."
                    )
                else:
                    pin_status = "INVALID_PIN"
                    rem = attempt_res["attempts_remaining"]
                    audit_msg = (
                        f"[AUTH] Invalid keypad PIN attempt (INVALID_PIN). "
                        f"{rem} attempts remaining."
                    )
                    llm_msg = (
                        f"[SYSTEM_AUTH_NOTICE] Caller entered an incorrect PIN on the secure keypad. "
                        f"{rem} attempts remaining. Politely ask them to try again on the keypad."
                    )

                await log_system_security_event(audit_msg, compliance_status="AUTH_BLOCKED")
                await safe_send_json(
                    {
                        "type": "pin_result",
                        "status": pin_status,
                        "attempts_remaining": attempt_res["attempts_remaining"],
                        "locked_until": attempt_res["locked_until"],
                        "kyc_status": auth_state["kyc_status"],
                        "full_name": auth_state["full_name"],
                    }
                )
                send_llm_system_notice(llm_msg)
                return

            await repo.reset_failed_pin_attempts(customer_id)
            profile = await repo.get_customer_by_id(customer_id)
        except (asyncpg.PostgresError, RuntimeError) as exc:
            logger.warning("handle_dtmf_pin DB error: %s", type(exc).__name__)
            await safe_send_json(
                {
                    "type": "pin_result",
                    "status": "SERVICE_UNAVAILABLE",
                    "attempts_remaining": None,
                    "locked_until": None,
                    "kyc_status": None,
                    "full_name": None,
                }
            )
            return

        update_session_auth_state(
            session_id,
            verified_customer_id=customer_id,
            verified_phone=str(pending_phone),
            pending_auth_phone=None,
            pending_auth_customer_id=None,
            auth_cleared=True,
        )
        await sync_adk_session_state(
            {
                "verified_customer_id": customer_id,
                "verified_phone": str(pending_phone),
                "pending_auth_phone": None,
                "pending_auth_customer_id": None,
            }
        )

        kyc_status = profile["kyc_status"] if profile else auth_state["kyc_status"]
        full_name = profile["full_name"] if profile else auth_state["full_name"]

        await log_system_security_event(
            "[AUTH] Caller authenticated via secure DTMF keypad (PIN_VERIFIED).",
            compliance_status="COMPLIANT",
        )
        await safe_send_json(
            {
                "type": "pin_result",
                "status": "VERIFIED",
                "attempts_remaining": 3,
                "locked_until": None,
                "kyc_status": kyc_status,
                "full_name": full_name,
            }
        )

        if profile and kyc_status == "VERIFIED":
            llm_msg = (
                f"[SYSTEM_AUTH_NOTICE] Caller {full_name} authenticated via secure keypad "
                f"(PIN_VERIFIED). KYC status is VERIFIED. You may now share "
                f"existing_sip_inr={profile['existing_sip_inr']} and "
                f"preapproved_loan_inr={profile['preapproved_loan_inr']}."
            )
        else:
            llm_msg = (
                f"[SYSTEM_AUTH_NOTICE] Caller {full_name} authenticated via secure keypad "
                f"(PIN_VERIFIED), but KYC status is {kyc_status}. Withhold personalized loan "
                "or SIP limits, explain pending KYC status, and offer generic calculators or "
                "an RM callback."
            )
        send_llm_system_notice(llm_msg)

    async def handle_dtmf_cancel() -> None:
        update_session_auth_state(
            session_id,
            pending_auth_phone=None,
            pending_auth_customer_id=None,
            auth_cleared=True,
        )
        await sync_adk_session_state(
            {"pending_auth_phone": None, "pending_auth_customer_id": None}
        )
        await log_system_security_event(
            "[AUTH] Caller cancelled keypad PIN verification (PIN_CANCELLED).",
            compliance_status="COMPLIANT",
        )
        await safe_send_json(
            {
                "type": "pin_result",
                "status": "CANCELLED",
                "attempts_remaining": None,
                "locked_until": None,
                "kyc_status": None,
                "full_name": None,
            }
        )
        send_llm_system_notice(
            "[SYSTEM_AUTH_NOTICE] Caller cancelled secure keypad PIN entry. Offer generic EMI "
            "or SIP calculators or an RM callback without personalized limits."
        )

    async def handle_callback_confirm(control: dict[str, Any]) -> None:
        raw_conf_id = control.get("confirmation_id")
        raw_decision = control.get("decision")
        if (
            not isinstance(raw_conf_id, str)
            or not raw_conf_id
            or raw_decision not in ("confirm", "cancel")
        ):
            await safe_send_json(
                {
                    "type": "callback_confirm_result",
                    "status": "INVALID",
                    "callback_id": None,
                    "deduplicated": None,
                }
            )
            return

        outcome, staged = consume_pending_callback(session_id, raw_conf_id)
        if outcome == "INVALID":
            await safe_send_json(
                {
                    "type": "callback_confirm_result",
                    "status": "INVALID",
                    "callback_id": None,
                    "deduplicated": None,
                }
            )
            return

        if outcome == "EXPIRED":
            await log_system_security_event(
                "[HITL] Pending RM callback confirmation expired before caller confirmed (EXPIRED).",
                compliance_status="COMPLIANT",
            )
            await safe_send_json(
                {
                    "type": "callback_confirm_result",
                    "status": "EXPIRED",
                    "callback_id": None,
                    "deduplicated": None,
                }
            )
            send_llm_system_notice(
                "[SYSTEM_HITL_NOTICE] The callback confirmation window expired before the caller "
                "confirmed. Ask if they would like to restage the callback."
            )
            return

        if raw_decision == "cancel" or staged is None:
            await log_system_security_event(
                "[HITL] Caller cancelled pending RM callback confirmation (CANCELLED).",
                compliance_status="COMPLIANT",
            )
            await safe_send_json(
                {
                    "type": "callback_confirm_result",
                    "status": "CANCELLED",
                    "callback_id": None,
                    "deduplicated": None,
                }
            )
            send_llm_system_notice(
                "[SYSTEM_HITL_NOTICE] Caller cancelled the pending callback request. Acknowledge "
                "politely and ask if they need anything else."
            )
            return

        try:
            callback_id, deduplicated = await repo.insert_callback(
                customer_id=staged.get("customer_id"),
                topic=str(staged["topic"]),
                preferred_slot=str(staged["preferred_slot"]),
                redacted_notes=str(staged["redacted_notes"]),
                session_id=session_id,
            )
        except (asyncpg.PostgresError, RuntimeError) as exc:
            logger.warning("handle_callback_confirm DB error: %s", type(exc).__name__)
            await safe_send_json(
                {
                    "type": "callback_confirm_result",
                    "status": "ERROR",
                    "callback_id": None,
                    "deduplicated": None,
                }
            )
            send_llm_system_notice(
                "[SYSTEM_HITL_NOTICE] Saving the callback failed due to a temporary service error. "
                "Apologize politely and ask the caller to try again shortly."
            )
            return

        await log_system_security_event(
            f"[HITL] Caller confirmed RM callback #{callback_id} ({staged.get('verification_state', 'UNVERIFIED')}).",
            compliance_status="COMPLIANT",
        )
        await safe_send_json(
            {
                "type": "callback_confirm_result",
                "status": "BOOKED",
                "callback_id": callback_id,
                "deduplicated": deduplicated,
            }
        )
        send_llm_system_notice(
            f"[SYSTEM_HITL_NOTICE] Caller confirmed and callback #{callback_id} is now saved in "
            f"PostgreSQL for {staged['preferred_slot']} "
            f"(verification: {staged.get('verification_state', 'UNVERIFIED')}). "
            f"Confirm callback ID {callback_id} politely to the caller."
        )

    async def flush_turn_buffers(
        is_barge_in: bool,
        ttfa_ms: int | None,
        turn_id: int | None = None,
    ) -> None:
        nonlocal flushing_agent_turn_id

        user_text = "".join(user_transcript_buf).strip()
        agent_text = "".join(agent_transcript_buf).strip()
        user_transcript_buf.clear()
        agent_transcript_buf.clear()

        if user_text:
            user_redaction = redact_pii(user_text)
            user_status = evaluate_compliance(
                "USER", user_redaction.redacted_text, user_redaction.detected_types
            )
            try:
                user_log = await repo.insert_audit_log(
                    session_id=session_id,
                    speaker="USER",
                    raw_redacted_text=user_redaction.redacted_text,
                    pii_detected_types=user_redaction.detected_types,
                    compliance_status=user_status,
                    ttfa_ms=None,
                    is_barge_in=is_barge_in,
                    tool_called=None,
                    turn_id=turn_id,
                )
                await safe_send_json({"type": "audit_update", "log": user_log})
            except (asyncpg.PostgresError, RuntimeError) as exc:
                logger.warning("flush USER audit DB error: %s", type(exc).__name__)

        if agent_text:
            tool_called_str = (
                ",".join(dict.fromkeys(pending_tools)) if pending_tools else None
            )
            tool_latency_ms = (
                sum(pending_tool_latencies) if pending_tool_latencies else None
            )
            flushing_agent_turn_id = turn_id
            early_metrics = (
                pending_client_metrics.pop(turn_id, {}) if turn_id is not None else {}
            )

            agent_redaction = redact_pii(agent_text)
            agent_status = evaluate_compliance(
                "AGENT", agent_redaction.redacted_text, agent_redaction.detected_types
            )
            try:
                agent_log = await repo.insert_audit_log(
                    session_id=session_id,
                    speaker="AGENT",
                    raw_redacted_text=agent_redaction.redacted_text,
                    pii_detected_types=agent_redaction.detected_types,
                    compliance_status=agent_status,
                    ttfa_ms=ttfa_ms,
                    server_ttfa_ms=ttfa_ms,
                    client_ttfa_ms=early_metrics.get("client_ttfa_ms"),
                    tool_latency_ms=tool_latency_ms,
                    barge_in_flush_ms=early_metrics.get("barge_in_flush_ms"),
                    turn_id=turn_id,
                    is_barge_in=is_barge_in,
                    tool_called=tool_called_str,
                )
                if turn_id is not None and turn_id in pending_client_metrics:
                    late = pending_client_metrics.pop(turn_id)
                    patched = await repo.attach_client_metrics(
                        session_id=session_id,
                        client_ttfa_ms=late.get("client_ttfa_ms"),
                        barge_in_flush_ms=late.get("barge_in_flush_ms"),
                        turn_id=turn_id,
                    )
                    if patched is not None:
                        agent_log = patched
                await safe_send_json({"type": "audit_update", "log": agent_log})
            except (asyncpg.PostgresError, RuntimeError) as exc:
                logger.warning("flush AGENT audit DB error: %s", type(exc).__name__)
            finally:
                flushing_agent_turn_id = None
                pending_tools.clear()
                pending_tool_latencies.clear()
                seen_response_ids.clear()
        elif is_barge_in and not user_text:
            early_metrics = (
                pending_client_metrics.pop(turn_id, {}) if turn_id is not None else {}
            )
            try:
                barge_log = await repo.insert_audit_log(
                    session_id=session_id,
                    speaker="SYSTEM",
                    raw_redacted_text="[Caller interrupted agent]",
                    pii_detected_types=[],
                    compliance_status="COMPLIANT",
                    ttfa_ms=ttfa_ms,
                    server_ttfa_ms=ttfa_ms,
                    barge_in_flush_ms=early_metrics.get("barge_in_flush_ms"),
                    turn_id=turn_id,
                    is_barge_in=True,
                    tool_called=None,
                )
                await safe_send_json({"type": "audit_update", "log": barge_log})
            except (asyncpg.PostgresError, RuntimeError) as exc:
                logger.warning("flush SYSTEM barge audit DB error: %s", type(exc).__name__)

    async def upstream() -> None:
        nonlocal muted, last_user_speech_ts
        while True:
            message = await websocket.receive()
            msg_type = message.get("type")
            if msg_type == "websocket.disconnect":
                break

            audio_chunk = message.get("bytes")
            if audio_chunk is not None:
                if not muted and audio_chunk:
                    if not agent_speaking and _pcm16_rms(audio_chunk) > SPEECH_RMS_THRESHOLD:
                        last_user_speech_ts = time.perf_counter()
                    live_request_queue.send_realtime(
                        types.Blob(data=audio_chunk, mime_type="audio/pcm;rate=16000")
                    )
                continue

            raw_text = message.get("text")
            if raw_text is not None:
                try:
                    control = json.loads(raw_text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(control, dict):
                    continue

                ctrl_type = control.get("type")
                if ctrl_type == "mute":
                    muted = bool(control.get("muted", False))
                elif ctrl_type == "dtmf_pin":
                    await handle_dtmf_pin(control.get("pin"))
                elif ctrl_type == "dtmf_cancel":
                    await handle_dtmf_cancel()
                elif ctrl_type == "callback_confirm":
                    await handle_callback_confirm(control)
                elif ctrl_type == "client_metrics":
                    req_turn_id = _to_optional_int(control.get("turn_id"))
                    if req_turn_id is None:
                        continue
                    c_ttfa = _to_optional_int(control.get("client_ttfa_ms"))
                    b_flush = _to_optional_int(control.get("barge_in_flush_ms"))
                    if c_ttfa is None and b_flush is None:
                        continue

                    if req_turn_id in (active_agent_turn_id, flushing_agent_turn_id):
                        bucket = pending_client_metrics.setdefault(req_turn_id, {})
                        if c_ttfa is not None:
                            bucket["client_ttfa_ms"] = c_ttfa
                        if b_flush is not None:
                            bucket["barge_in_flush_ms"] = b_flush
                    else:
                        try:
                            updated_log = await repo.attach_client_metrics(
                                session_id=session_id,
                                client_ttfa_ms=c_ttfa,
                                barge_in_flush_ms=b_flush,
                                turn_id=req_turn_id,
                            )
                            if updated_log is not None:
                                await safe_send_json({"type": "audit_update", "log": updated_log})
                            elif req_turn_id > 0:
                                bucket = pending_client_metrics.setdefault(req_turn_id, {})
                                if c_ttfa is not None:
                                    bucket["client_ttfa_ms"] = c_ttfa
                                if b_flush is not None:
                                    bucket["barge_in_flush_ms"] = b_flush
                        except (asyncpg.PostgresError, RuntimeError) as exc:
                            logger.warning("attach_client_metrics DB error: %s", type(exc).__name__)
                elif ctrl_type == "end_call":
                    await safe_send_json({"type": "status", "state": "ended"})
                    break

    async def downstream() -> None:
        nonlocal agent_speaking, last_user_speech_ts, ttfa_recorded
        nonlocal current_turn_ttfa_ms, current_turn_id, active_agent_turn_id

        async for event in runner.run_live(
            user_id=user_id,
            session_id=session_id,
            live_request_queue=live_request_queue,
            run_config=run_config,
        ):
            if hasattr(event, "get_function_calls"):
                for fn_call in event.get_function_calls() or []:
                    fn_name = getattr(fn_call, "name", None)
                    if fn_name:
                        pending_tools.append(fn_name)

            if hasattr(event, "get_function_responses"):
                for fn_resp in event.get_function_responses() or []:
                    await handle_tool_response(fn_resp)

            input_tx = getattr(event, "input_transcription", None)
            if input_tx and _append_transcription(user_transcript_buf, input_tx):
                if not agent_speaking:
                    last_user_speech_ts = time.perf_counter()

            output_tx = getattr(event, "output_transcription", None)
            if output_tx:
                _append_transcription(agent_transcript_buf, output_tx)

            content = getattr(event, "content", None)
            if content and getattr(content, "parts", None):
                for part in content.parts:
                    part_fn_call = getattr(part, "function_call", None)
                    if part_fn_call and getattr(part_fn_call, "name", None):
                        pending_tools.append(part_fn_call.name)

                    part_fn_resp = getattr(part, "function_response", None)
                    if part_fn_resp:
                        await handle_tool_response(part_fn_resp)

                    inline_data = getattr(part, "inline_data", None)
                    if inline_data and getattr(inline_data, "data", None):
                        mime_type = getattr(inline_data, "mime_type", "") or ""
                        if mime_type.startswith("audio/pcm") or not mime_type:
                            audio_bytes = inline_data.data
                            if audio_bytes:
                                if not ttfa_recorded:
                                    current_turn_id += 1
                                    active_agent_turn_id = current_turn_id
                                    if last_user_speech_ts is not None:
                                        current_turn_ttfa_ms = max(
                                            0,
                                            int((time.perf_counter() - last_user_speech_ts) * 1000),
                                        )
                                    else:
                                        current_turn_ttfa_ms = 0
                                    ttfa_recorded = True
                                    agent_speaking = True
                                    await safe_send_json(
                                        {"type": "turn_start", "turn_id": current_turn_id}
                                    )
                                    await safe_send_json(
                                        {
                                            "type": "metrics",
                                            "turn_id": current_turn_id,
                                            "ttfa_ms": current_turn_ttfa_ms,
                                        }
                                    )
                                    await safe_send_json({"type": "status", "state": "speaking"})
                                await websocket.send_bytes(audio_bytes)

            if getattr(event, "interrupted", False):
                agent_speaking = False
                interrupted_turn_id = active_agent_turn_id
                await safe_send_json(
                    {"type": "interrupted", "turn_id": interrupted_turn_id}
                )
                await safe_send_json({"type": "status", "state": "interrupted"})
                await flush_turn_buffers(
                    is_barge_in=True,
                    ttfa_ms=current_turn_ttfa_ms,
                    turn_id=interrupted_turn_id,
                )
                active_agent_turn_id = None
                ttfa_recorded = False
                current_turn_ttfa_ms = None
            elif getattr(event, "turn_complete", False):
                agent_speaking = False
                completed_turn_id = active_agent_turn_id
                await flush_turn_buffers(
                    is_barge_in=False,
                    ttfa_ms=current_turn_ttfa_ms,
                    turn_id=completed_turn_id,
                )
                active_agent_turn_id = None
                ttfa_recorded = False
                current_turn_ttfa_ms = None
                await safe_send_json({"type": "status", "state": "listening"})

    await safe_send_json({"type": "status", "state": "listening"})

    upstream_task = asyncio.create_task(upstream())
    downstream_task = asyncio.create_task(downstream())

    try:
        done, pending = await asyncio.wait(
            [upstream_task, downstream_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        for task in done:
            exc = task.exception()
            if exc is not None and not isinstance(exc, WebSocketDisconnect):
                raise exc
    except WebSocketDisconnect:
        pass
    finally:
        entry["state"] = "closed"
        entry["closed_at"] = time.time()
        for task in (upstream_task, downstream_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(upstream_task, downstream_task, return_exceptions=True)
        live_request_queue.close()

        if user_transcript_buf or agent_transcript_buf:
            try:
                await flush_turn_buffers(
                    is_barge_in=False,
                    ttfa_ms=current_turn_ttfa_ms,
                    turn_id=active_agent_turn_id,
                )
            except Exception as exc:
                logger.warning("Disconnect buffer flush error: %s", type(exc).__name__)

        clear_pending_callback(session_id)
        clear_session_auth_state(session_id)
        try:
            await session_service.delete_session(
                app_name=APP_NAME,
                user_id=user_id,
                session_id=session_id,
            )
        except Exception as exc:
            logger.warning("ADK delete_session cleanup warning: %s", type(exc).__name__)

        try:
            await repo.finalize_session(session_id)
        except (asyncpg.PostgresError, RuntimeError) as exc:
            logger.warning("finalize_session DB error: %s", type(exc).__name__)

        await safe_send_json({"type": "status", "state": "ended"})


# Mount static frontend files AFTER API and WebSocket routes
app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
