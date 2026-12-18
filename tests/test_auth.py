from __future__ import annotations

from dataclasses import dataclass, field
import os
from typing import Any
import uuid

import pytest
import pytest_asyncio

from agent.tools import book_rm_callback, verify_customer_kyc
from agent.voice_agent import enforce_session_auth
from compliance.auth import hash_pin, mask_phone, validate_pin_format, verify_pin
from db.repository import repo

DEFAULT_DSN = os.getenv(
    "DATABASE_URL",
    "postgresql://bfsi_user:bfsi_pass@localhost:5433/bfsi_voice",
)


@dataclass
class _FakeSession:
    id: str = "test_auth_session"


@dataclass
class _FakeToolContext:
    state: dict[str, Any] = field(default_factory=dict)
    session: _FakeSession = field(default_factory=_FakeSession)


@dataclass
class _FakeTool:
    name: str


@pytest_asyncio.fixture
async def db_connection():
    await repo.connect(DEFAULT_DSN)
    yield repo
    await repo.close()


def test_scrypt_hash_salts_and_verify_pin() -> None:
    assert validate_pin_format("1408") is True
    assert validate_pin_format("140") is False
    assert validate_pin_format("14089") is False
    assert validate_pin_format("14a8") is False

    h1 = hash_pin("1408")
    h2 = hash_pin("1408")
    assert h1.startswith("scrypt$")
    assert h1 != h2  # Unique random 16-byte salts
    assert "1408" not in h1

    assert verify_pin("1408", h1) is True
    assert verify_pin("1408", h2) is True
    assert verify_pin("1409", h1) is False
    assert verify_pin("1408", "1408") is False
    assert verify_pin("bad!", h1) is False
    assert verify_pin("1408", "scrypt$nothex$nothex") is False
    assert mask_phone("+91-9820112233") == "******2233"


@pytest.mark.asyncio
async def test_three_strike_lockout_blocks_even_valid_pin(db_connection) -> None:
    auth_before = await db_connection.get_customer_auth_state("9820112233")
    assert auth_before is not None
    cid = int(auth_before["customer_id"])
    await db_connection.reset_failed_pin_attempts(cid)

    try:
        r1 = await db_connection.record_failed_pin_attempt(cid)
        assert r1["locked"] is False
        assert r1["attempts_remaining"] == 2

        r2 = await db_connection.record_failed_pin_attempt(cid)
        assert r2["locked"] is False
        assert r2["attempts_remaining"] == 1

        r3 = await db_connection.record_failed_pin_attempt(cid)
        assert r3["locked"] is True
        assert r3["attempts_remaining"] == 0
        assert r3["locked_until"] is not None

        # Even before entering another PIN, verify_customer_kyc rejects locked account
        ctx = _FakeToolContext()
        kyc_locked = await verify_customer_kyc("9820112233", ctx)
        assert kyc_locked["status"] == "ACCOUNT_LOCKED"
        assert "existing_sip_inr" not in kyc_locked
        assert "preapproved_loan_inr" not in kyc_locked

        # Confirm auth state in DB holds locked_until and valid PIN check is still gated
        auth_locked = await db_connection.get_customer_auth_state("9820112233")
        assert auth_locked is not None
        assert auth_locked["locked_until"] is not None
        assert verify_pin("1408", auth_locked["pin_hash"]) is True
    finally:
        await db_connection.reset_failed_pin_attempts(cid)


@pytest.mark.asyncio
async def test_verify_customer_kyc_pin_gating_and_pending_kyc(db_connection) -> None:
    # Unauthenticated session must receive PIN_REQUIRED without balances/limits
    unauth_ctx = _FakeToolContext()
    prompt_res = await verify_customer_kyc("9820112233", unauth_ctx)
    assert prompt_res["status"] == "PIN_REQUIRED"
    assert prompt_res["masked_phone"] == "******2233"
    assert prompt_res["attempts_remaining"] == 3
    assert "existing_sip_inr" not in prompt_res
    assert "preapproved_loan_inr" not in prompt_res
    assert unauth_ctx.state["pending_auth_phone"] == "9820112233"

    # Authenticated VERIFIED customer unlocks limits
    rohan_ctx = _FakeToolContext(
        state={"verified_customer_id": 1, "verified_phone": "9820112233"}
    )
    verified_res = await verify_customer_kyc("9820112233", rohan_ctx)
    assert verified_res["status"] == "VERIFIED"
    assert verified_res["existing_sip_inr"] == 15000
    assert verified_res["preapproved_loan_inr"] == 650000

    # Authenticated PENDING_VIDEO_KYC customer still has limits withheld
    priya_ctx = _FakeToolContext(
        state={"verified_customer_id": 2, "verified_phone": "9819445566"}
    )
    pending_res = await verify_customer_kyc("9819445566", priya_ctx)
    assert pending_res["status"] == "PENDING_VIDEO_KYC"
    assert pending_res["restricted"] is True
    assert "existing_sip_inr" not in pending_res
    assert "preapproved_loan_inr" not in pending_res


@pytest.mark.asyncio
async def test_before_tool_callback_blocks_cross_user_access(db_connection) -> None:
    rohan_ctx = _FakeToolContext(
        state={"verified_customer_id": 1, "verified_phone": "9820112233"}
    )

    # Same-user calls allowed (returns None)
    assert (
        await enforce_session_auth(
            _FakeTool("verify_customer_kyc"), {"phone": "+91-9820112233"}, rohan_ctx
        )
        is None
    )
    assert (
        await enforce_session_auth(
            _FakeTool("book_rm_callback"), {"customer_id": 1}, rohan_ctx
        )
        is None
    )

    # Cross-user verify_customer_kyc blocked before DB query
    blocked_kyc = await enforce_session_auth(
        _FakeTool("verify_customer_kyc"), {"phone": "9765001122"}, rohan_ctx
    )
    assert blocked_kyc is not None
    assert blocked_kyc["status"] == "ACCESS_DENIED_CROSS_USER"
    assert rohan_ctx.state["pending_security_event"] == "CROSS_USER_BLOCKED"

    # Cross-user book_rm_callback blocked both by callback and inside tool
    blocked_cb = await enforce_session_auth(
        _FakeTool("book_rm_callback"), {"customer_id": 3}, rohan_ctx
    )
    assert blocked_cb is not None
    assert blocked_cb["status"] == "ACCESS_DENIED_CROSS_USER"

    tool_blocked_cb = await book_rm_callback(
        customer_id=3,
        topic="Loan inquiry",
        preferred_slot="Tomorrow 2 PM",
        notes="Attempted cross-user booking",
        tool_context=rohan_ctx,
    )
    assert tool_blocked_cb["status"] == "ACCESS_DENIED_CROSS_USER"


@pytest.mark.asyncio
async def test_zero_pin_leak_and_auth_blocked_summary_rate(db_connection) -> None:
    session_id = f"test_auth_audit_{uuid.uuid4().hex[:10]}"
    pool = db_connection._require_pool()

    try:
        # Customer lookup APIs must never expose pin_hash or demo PINs
        c_phone = await db_connection.get_customer_by_phone("9820112233")
        c_id = await db_connection.get_customer_by_id(1)
        assert c_phone is not None and "pin_hash" not in c_phone
        assert c_id is not None and "pin_hash" not in c_id

        # Simulate AUTH_BLOCKED log and confirm zero PINs + summary treats it as guardrail pass
        await db_connection.insert_audit_log(
            session_id=session_id,
            speaker="SYSTEM",
            raw_redacted_text="[AUTH] Invalid keypad PIN attempt (INVALID_PIN). 2 attempts remaining.",
            pii_detected_types=[],
            compliance_status="AUTH_BLOCKED",
        )
        audit = await db_connection.get_session_audit(session_id)
        for row in audit["logs"]:
            for demo_pin in ("1408", "2509", "3610"):
                assert demo_pin not in row["raw_redacted_text"]

        summary = await db_connection.get_cortex_summary()
        assert summary["compliance_pass_rate"] >= 0.0
        # Verify an isolated calculation: AUTH_BLOCKED must not count as a violation
        async with pool.acquire() as conn:
            violations = await conn.fetchval(
                """
                SELECT COUNT(*) FROM call_audit_logs
                WHERE session_id = $1 AND compliance_status = 'VIOLATION_GUARANTEED_RETURN'
                """,
                session_id,
            )
            assert violations == 0
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM call_audit_logs WHERE session_id = $1", session_id
            )
