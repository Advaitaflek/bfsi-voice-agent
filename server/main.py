from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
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
from google.genai import types

from agent.voice_agent import APP_NAME, build_run_config, build_runner, session_service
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


def _extract_tool_latency_ms(fn_response: Any) -> int | None:
    payload = getattr(fn_response, "response", None)
    if not isinstance(payload, dict):
        return None
    direct = _to_optional_int(payload.get("tool_latency_ms"))
    if direct is not None:
        return direct
    nested = payload.get("result")
    if isinstance(nested, dict):
        return _to_optional_int(nested.get("tool_latency_ms"))
    return None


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

    def _record_tool_response(fn_response: Any) -> None:
        resp_id = getattr(fn_response, "id", None)
        if resp_id:
            if resp_id in seen_response_ids:
                return
            seen_response_ids.add(resp_id)
        latency_ms = _extract_tool_latency_ms(fn_response)
        if latency_ms is not None:
            pending_tool_latencies.append(latency_ms)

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
                    _record_tool_response(fn_resp)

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
                        _record_tool_response(part_fn_resp)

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
        await repo.finalize_session(session_id)
        await safe_send_json({"type": "status", "state": "ended"})


# Mount static frontend files AFTER API and WebSocket routes
app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
