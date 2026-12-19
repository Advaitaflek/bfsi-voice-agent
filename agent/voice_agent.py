from __future__ import annotations

import logging
import os
from typing import Any

from dotenv import load_dotenv
from google.adk.agents import Agent
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools import BaseTool, ToolContext
from google.genai import types

from agent.prompts import SYSTEM_PROMPT
from agent.tools import (
    book_rm_callback,
    calculate_sip_or_loan_plan,
    cancel_rm_callback,
    normalize_phone,
    verify_customer_kyc,
)
from compliance.auth import (
    parse_customer_id,
    sync_tool_context_auth_state,
    update_session_auth_state,
)

load_dotenv()

APP_NAME = "bfsi_voice_agent"
session_service = InMemorySessionService()
logger = logging.getLogger(__name__)


async def enforce_session_auth(
    tool: BaseTool, args: dict[str, Any], tool_context: ToolContext
) -> dict[str, Any] | None:
    """ADK before_tool_callback enforcing session-bound auth and unverified callback isolation."""
    session_id = sync_tool_context_auth_state(tool_context)
    verified_cid = tool_context.state.get("verified_customer_id")
    tool_name = getattr(tool, "name", "")
    verified_phone = tool_context.state.get("verified_phone")

    if tool_name == "verify_customer_kyc" and verified_cid is not None:
        requested_phone = normalize_phone(str(args.get("phone", "")))
        if requested_phone and requested_phone != verified_phone:
            tool_context.state["pending_security_event"] = "CROSS_USER_BLOCKED"
            if session_id:
                update_session_auth_state(
                    session_id, pending_security_event="CROSS_USER_BLOCKED"
                )
            return {
                "status": "ACCESS_DENIED_CROSS_USER",
                "message": (
                    "This session is already verified for another customer. "
                    "Cross-account access is blocked."
                ),
            }

    if tool_name == "book_rm_callback":
        if verified_cid is None:
            if args.get("customer_id") is not None:
                logger.info(
                    "[AUTH] Stripped model-supplied customer_id for unverified callback."
                )
            args["customer_id"] = None
            raw_notes = str(args.get("notes") or "").strip()
            if not raw_notes.startswith("[UNVERIFIED]"):
                args["notes"] = f"[UNVERIFIED] {raw_notes}".strip()
            else:
                args["notes"] = raw_notes
            return None

        ok, requested_cid = parse_customer_id(args.get("customer_id"))
        if not ok:
            return {
                "status": "INVALID_CUSTOMER_ID",
                "message": "Invalid customer_id; expected an integer or null.",
            }
        if requested_cid is not None and requested_cid != int(verified_cid):
            tool_context.state["pending_security_event"] = "CROSS_USER_BLOCKED"
            if session_id:
                update_session_auth_state(
                    session_id, pending_security_event="CROSS_USER_BLOCKED"
                )
            return {
                "status": "ACCESS_DENIED_CROSS_USER",
                "message": (
                    "This session is already verified for another customer. "
                    "Cross-account callback booking is blocked."
                ),
            }
        if requested_cid is None:
            args["customer_id"] = int(verified_cid)
        return None

    if tool_name == "cancel_rm_callback":
        ok, requested_cb_id = parse_customer_id(args.get("callback_id"))
        if not ok or requested_cb_id is None or requested_cb_id <= 0:
            return {
                "status": "INVALID_CALLBACK_ID",
                "message": "Invalid callback_id; expected a positive integer.",
            }
        return None

    return None


def build_agent() -> Agent:
    """Create the Aarav BFSI ADK Agent configured with deterministic PostgreSQL tools."""
    model_name = os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live")
    return Agent(
        name="aarav_bfsi_agent",
        model=model_name,
        description="Compliant Hinglish BFSI Voice Agent for FinTrust India.",
        instruction=SYSTEM_PROMPT,
        tools=[
            verify_customer_kyc,
            calculate_sip_or_loan_plan,
            book_rm_callback,
            cancel_rm_callback,
        ],
        before_tool_callback=enforce_session_auth,
    )


def build_runner() -> Runner:
    """Create a Google ADK Runner bound to the shared InMemorySessionService."""
    return Runner(
        app_name=APP_NAME,
        agent=build_agent(),
        session_service=session_service,
    )


def build_run_config() -> RunConfig:
    """Create bidirectional audio streaming RunConfig with input/output transcription."""
    return RunConfig(
        streaming_mode=StreamingMode.BIDI,
        response_modalities=["AUDIO"],
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
    )
