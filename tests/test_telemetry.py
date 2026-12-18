from __future__ import annotations

from dataclasses import dataclass, field
import os
from typing import Any
import uuid

import pytest
import pytest_asyncio

from agent.tools import (
    book_rm_callback,
    calculate_sip_or_loan_plan,
    verify_customer_kyc,
)
from db.repository import repo

DEFAULT_DSN = os.getenv(
    "DATABASE_URL",
    "postgresql://bfsi_user:bfsi_pass@localhost:5433/bfsi_voice",
)


@dataclass
class _FakeSession:
    id: str = "test_tel_session"


@dataclass
class _FakeToolContext:
    state: dict[str, Any] = field(default_factory=dict)
    session: _FakeSession = field(default_factory=_FakeSession)


@pytest_asyncio.fixture
async def db_connection():
    await repo.connect(DEFAULT_DSN)
    yield repo
    await repo.close()


@pytest.mark.asyncio
async def test_tools_include_tool_latency_ms(db_connection) -> None:
    ctx = _FakeToolContext(
        state={"verified_customer_id": 1, "verified_phone": "9820112233"}
    )
    kyc_res = await verify_customer_kyc("9820112233", ctx)
    assert isinstance(kyc_res["tool_latency_ms"], int)
    assert kyc_res["tool_latency_ms"] >= 0

    calc_res = await calculate_sip_or_loan_plan("LOAN", 250000, 24)
    assert isinstance(calc_res["tool_latency_ms"], int)
    assert calc_res["tool_latency_ms"] >= 0

    cb_res = await book_rm_callback(
        customer_id=1,
        topic="Telemetry latency check",
        preferred_slot="Tomorrow 4:00 PM",
        notes="Clean callback note",
        tool_context=ctx,
    )
    assert isinstance(cb_res["tool_latency_ms"], int)
    assert cb_res["tool_latency_ms"] >= 0

    pool = db_connection._require_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM callbacks WHERE callback_id = $1", cb_res["callback_id"]
        )


@pytest.mark.asyncio
async def test_session_upsert_finalize_and_client_metrics(db_connection) -> None:
    session_id = f"test_tel_{uuid.uuid4().hex[:12]}"
    pool = db_connection._require_pool()

    try:
        await db_connection.upsert_session_start(session_id)

        await db_connection.insert_audit_log(
            session_id=session_id,
            speaker="USER",
            raw_redacted_text="Mera loan limit batao",
            pii_detected_types=[],
            compliance_status="COMPLIANT",
            is_barge_in=False,
        )
        agent_row = await db_connection.insert_audit_log(
            session_id=session_id,
            speaker="AGENT",
            raw_redacted_text="Aapka pre-approved loan 650000 hai.",
            pii_detected_types=[],
            compliance_status="COMPLIANT",
            ttfa_ms=420,
            server_ttfa_ms=420,
            tool_latency_ms=14,
            is_barge_in=True,
            tool_called="verify_customer_kyc,calculate_sip_or_loan_plan",
        )
        await db_connection.insert_audit_log(
            session_id=session_id,
            speaker="AGENT",
            raw_redacted_text="Isme pakka return milega.",
            pii_detected_types=[],
            compliance_status="VIOLATION_GUARANTEED_RETURN",
            ttfa_ms=510,
            server_ttfa_ms=510,
            is_barge_in=False,
        )

        # Attach client_ttfa_ms then barge_in_flush_ms incrementally on latest row
        updated_1 = await db_connection.attach_client_metrics(
            session_id=session_id, client_ttfa_ms=610
        )
        assert updated_1 is not None
        assert updated_1["client_ttfa_ms"] == 610
        assert updated_1["barge_in_flush_ms"] is None

        updated_2 = await db_connection.attach_client_metrics(
            session_id=session_id, barge_in_flush_ms=28
        )
        assert updated_2 is not None
        assert updated_2["client_ttfa_ms"] == 610
        assert updated_2["barge_in_flush_ms"] == 28

        # Verify earlier agent row retained server_ttfa_ms & tool_latency_ms
        assert agent_row["server_ttfa_ms"] == 420
        assert agent_row["tool_latency_ms"] == 14

        rollup = await db_connection.finalize_session(session_id)
        assert rollup is not None
        assert rollup["session_id"] == session_id
        assert rollup["ended_at"] is not None
        assert rollup["duration_sec"] >= 0
        assert rollup["total_turns"] == 3
        assert rollup["barge_in_count"] == 1
        assert rollup["tool_calls_count"] == 2
        assert rollup["compliance_violations"] == 1
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM call_audit_logs WHERE session_id = $1", session_id
            )
            await conn.execute(
                "DELETE FROM call_sessions WHERE session_id = $1", session_id
            )


@pytest.mark.asyncio
async def test_cortex_summary_percentiles(db_connection) -> None:
    session_id = f"test_pct_{uuid.uuid4().hex[:12]}"
    pool = db_connection._require_pool()

    try:
        # Insert 10 known latencies across server/client splits
        latencies = [100, 200, 300, 400, 500, 600, 700, 800, 900, 1000]
        for idx, lat in enumerate(latencies):
            await db_connection.insert_audit_log(
                session_id=session_id,
                speaker="AGENT",
                raw_redacted_text=f"Turn {idx}",
                pii_detected_types=[],
                compliance_status="COMPLIANT",
                ttfa_ms=lat,
                server_ttfa_ms=lat,
                client_ttfa_ms=lat + 50 if idx % 2 == 0 else None,
            )

        summary = await db_connection.get_cortex_summary()
        assert summary["total_sessions"] >= 1
        assert isinstance(summary["avg_ttfa_ms"], int)
        assert isinstance(summary["p50_ttfa_ms"], int)
        assert isinstance(summary["p95_ttfa_ms"], int)
        assert summary["p50_ttfa_ms"] > 0
        assert summary["p95_ttfa_ms"] >= summary["p50_ttfa_ms"]
        assert isinstance(summary["compliance_pass_rate"], float)
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM call_audit_logs WHERE session_id = $1", session_id
            )
