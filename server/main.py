from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import time
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from google.adk.agents import LiveRequestQueue
from google.adk.events import Event, EventActions
from google.genai import types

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

DEFAULT_DATABASE_URL = "postgresql://bfsi_user:bfsi_pass@localhost:5433/bfsi_voice"
FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
SPEECH_RMS_THRESHOLD = 500.0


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


@app.get("/api/audit/{session_id}")
async def get_session_audit(session_id: str) -> dict[str, Any]:
    """Return all audit logs for a session and recent RM callback entries."""
    return await repo.get_session_audit(session_id)


@app.get("/api/metrics/summary")
async def get_metrics_summary() -> dict[str, Any]:
    """Return aggregate Cortex-Lite telemetry metrics across stored call logs."""
    return await repo.get_cortex_summary()


@app.websocket("/ws/call/{session_id}")
async def call_websocket(websocket: WebSocket, session_id: str) -> None:
    """Full-duplex audio and telemetry WebSocket bridge to Google ADK Live."""
    await websocket.accept()
    await repo.upsert_session_start(session_id)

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
    pending_client_ttfa_ms: int | None = None
    pending_barge_in_flush_ms: int | None = None

    async def safe_send_json(payload: dict[str, Any]) -> None:
        try:
            await websocket.send_json(payload)
        except (WebSocketDisconnect, RuntimeError):
            pass

    async def log_system_security_event(
        text: str, compliance_status: str = "COMPLIANT"
    ) -> None:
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

    async def handle_dtmf_pin(raw_pin: Any) -> None:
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

        auth_state = await repo.get_customer_auth_state(str(pending_phone))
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

        if locked_until is not None and locked_until <= now_utc:
            await repo.reset_failed_pin_attempts(customer_id)

        if not verify_pin(pin, auth_state.get("pin_hash") or ""):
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

        profile = await repo.get_customer_by_id(customer_id)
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

    async def flush_turn_buffers(is_barge_in: bool, ttfa_ms: int | None) -> None:
        nonlocal pending_client_ttfa_ms, pending_barge_in_flush_ms

        user_text = "".join(user_transcript_buf).strip()
        agent_text = "".join(agent_transcript_buf).strip()
        user_transcript_buf.clear()
        agent_transcript_buf.clear()

        if user_text:
            user_redaction = redact_pii(user_text)
            user_status = evaluate_compliance(
                "USER", user_redaction.redacted_text, user_redaction.detected_types
            )
            user_log = await repo.insert_audit_log(
                session_id=session_id,
                speaker="USER",
                raw_redacted_text=user_redaction.redacted_text,
                pii_detected_types=user_redaction.detected_types,
                compliance_status=user_status,
                ttfa_ms=None,
                is_barge_in=is_barge_in,
                tool_called=None,
            )
            await safe_send_json({"type": "audit_update", "log": user_log})

        if agent_text:
            tool_called_str = (
                ",".join(dict.fromkeys(pending_tools)) if pending_tools else None
            )
            tool_latency_ms = (
                sum(pending_tool_latencies) if pending_tool_latencies else None
            )
            c_ttfa = pending_client_ttfa_ms
            b_flush = pending_barge_in_flush_ms
            pending_client_ttfa_ms = None
            pending_barge_in_flush_ms = None

            agent_redaction = redact_pii(agent_text)
            agent_status = evaluate_compliance(
                "AGENT", agent_redaction.redacted_text, agent_redaction.detected_types
            )
            agent_log = await repo.insert_audit_log(
                session_id=session_id,
                speaker="AGENT",
                raw_redacted_text=agent_redaction.redacted_text,
                pii_detected_types=agent_redaction.detected_types,
                compliance_status=agent_status,
                ttfa_ms=ttfa_ms,
                server_ttfa_ms=ttfa_ms,
                client_ttfa_ms=c_ttfa,
                tool_latency_ms=tool_latency_ms,
                barge_in_flush_ms=b_flush,
                is_barge_in=is_barge_in,
                tool_called=tool_called_str,
            )
            pending_tools.clear()
            pending_tool_latencies.clear()
            seen_response_ids.clear()
            await safe_send_json({"type": "audit_update", "log": agent_log})
        elif is_barge_in and not user_text:
            b_flush = pending_barge_in_flush_ms
            pending_barge_in_flush_ms = None
            barge_log = await repo.insert_audit_log(
                session_id=session_id,
                speaker="SYSTEM",
                raw_redacted_text="[Caller interrupted agent]",
                pii_detected_types=[],
                compliance_status="COMPLIANT",
                ttfa_ms=ttfa_ms,
                server_ttfa_ms=ttfa_ms,
                barge_in_flush_ms=b_flush,
                is_barge_in=True,
                tool_called=None,
            )
            await safe_send_json({"type": "audit_update", "log": barge_log})

    async def upstream() -> None:
        nonlocal muted, last_user_speech_ts, pending_client_ttfa_ms, pending_barge_in_flush_ms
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
                ctrl_type = control.get("type")
                if ctrl_type == "mute":
                    muted = bool(control.get("muted", False))
                elif ctrl_type == "dtmf_pin":
                    await handle_dtmf_pin(control.get("pin"))
                elif ctrl_type == "dtmf_cancel":
                    await handle_dtmf_cancel()
                elif ctrl_type == "client_metrics":
                    c_ttfa = _to_optional_int(control.get("client_ttfa_ms"))
                    b_flush = _to_optional_int(control.get("barge_in_flush_ms"))
                    if agent_speaking or agent_transcript_buf:
                        if c_ttfa is not None:
                            pending_client_ttfa_ms = c_ttfa
                        if b_flush is not None:
                            pending_barge_in_flush_ms = b_flush
                    else:
                        updated_log = await repo.attach_client_metrics(
                            session_id=session_id,
                            client_ttfa_ms=c_ttfa,
                            barge_in_flush_ms=b_flush,
                        )
                        if updated_log is not None:
                            await safe_send_json({"type": "audit_update", "log": updated_log})
                elif ctrl_type == "end_call":
                    await safe_send_json({"type": "status", "state": "ended"})
                    break

    async def downstream() -> None:
        nonlocal agent_speaking, last_user_speech_ts, ttfa_recorded, current_turn_ttfa_ms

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
                                        {"type": "metrics", "ttfa_ms": current_turn_ttfa_ms}
                                    )
                                    await safe_send_json({"type": "status", "state": "speaking"})
                                await websocket.send_bytes(audio_bytes)

            if getattr(event, "interrupted", False):
                agent_speaking = False
                await safe_send_json({"type": "interrupted"})
                await safe_send_json({"type": "status", "state": "interrupted"})
                await flush_turn_buffers(is_barge_in=True, ttfa_ms=current_turn_ttfa_ms)
                ttfa_recorded = False
                current_turn_ttfa_ms = None
            elif getattr(event, "turn_complete", False):
                agent_speaking = False
                await flush_turn_buffers(is_barge_in=False, ttfa_ms=current_turn_ttfa_ms)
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
        for task in (upstream_task, downstream_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(upstream_task, downstream_task, return_exceptions=True)
        live_request_queue.close()
        clear_session_auth_state(session_id)
        await repo.finalize_session(session_id)
        await safe_send_json({"type": "status", "state": "ended"})


# Mount static frontend files AFTER API and WebSocket routes
app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
