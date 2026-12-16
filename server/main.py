from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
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
    last_tool_called: str | None = None
    muted = False
    last_user_speech_ts: float | None = None
    ttfa_recorded = False
    current_turn_ttfa_ms: int | None = None

    async def safe_send_json(payload: dict[str, Any]) -> None:
        try:
            await websocket.send_json(payload)
        except (WebSocketDisconnect, RuntimeError):
            pass

    async def flush_turn_buffers(is_barge_in: bool, ttfa_ms: int | None) -> None:
        nonlocal last_tool_called

        user_text = "".join(user_transcript_buf).strip()
        agent_text = "".join(agent_transcript_buf).strip()
        user_transcript_buf.clear()
        agent_transcript_buf.clear()

        tool_name = last_tool_called
        last_tool_called = None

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
                is_barge_in=is_barge_in,
                tool_called=tool_name,
            )
            await safe_send_json({"type": "audit_update", "log": agent_log})
        elif is_barge_in and not user_text:
            barge_log = await repo.insert_audit_log(
                session_id=session_id,
                speaker="SYSTEM",
                raw_redacted_text="[Caller interrupted agent]",
                pii_detected_types=[],
                compliance_status="COMPLIANT",
                ttfa_ms=ttfa_ms,
                is_barge_in=True,
                tool_called=tool_name,
            )
            await safe_send_json({"type": "audit_update", "log": barge_log})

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
                elif ctrl_type == "end_call":
                    await safe_send_json({"type": "status", "state": "ended"})
                    break

    async def downstream() -> None:
        nonlocal last_tool_called, last_user_speech_ts, ttfa_recorded, current_turn_ttfa_ms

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
                        last_tool_called = fn_name

            input_tx = getattr(event, "input_transcription", None)
            if input_tx and getattr(input_tx, "text", None):
                user_transcript_buf.append(input_tx.text)
                last_user_speech_ts = time.perf_counter()

            output_tx = getattr(event, "output_transcription", None)
            if output_tx and getattr(output_tx, "text", None):
                agent_transcript_buf.append(output_tx.text)

            content = getattr(event, "content", None)
            if content and getattr(content, "parts", None):
                for part in content.parts:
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
                                    await safe_send_json(
                                        {"type": "metrics", "ttfa_ms": current_turn_ttfa_ms}
                                    )
                                    await safe_send_json({"type": "status", "state": "speaking"})
                                await websocket.send_bytes(audio_bytes)

            if getattr(event, "interrupted", False):
                await safe_send_json({"type": "interrupted"})
                await safe_send_json({"type": "status", "state": "interrupted"})
                await flush_turn_buffers(is_barge_in=True, ttfa_ms=current_turn_ttfa_ms)
                ttfa_recorded = False
                current_turn_ttfa_ms = None
            elif getattr(event, "turn_complete", False):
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
        await safe_send_json({"type": "status", "state": "ended"})


# Mount static frontend files AFTER API and WebSocket routes
app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
