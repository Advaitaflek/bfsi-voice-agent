from __future__ import annotations

import os

from dotenv import load_dotenv
from google.adk.agents import Agent
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from agent.prompts import SYSTEM_PROMPT
from agent.tools import (
    book_rm_callback,
    calculate_sip_or_loan_plan,
    verify_customer_kyc,
)

load_dotenv()

APP_NAME = "bfsi_voice_agent"
session_service = InMemorySessionService()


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
        ],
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
