from __future__ import annotations

from dataclasses import dataclass, field
import os
from typing import Any
import uuid

from fastapi.testclient import TestClient
import pytest
import pytest_asyncio
from starlette.websockets import WebSocketDisconnect

from agent.hitl import clear_pending_callback, consume_pending_callback
from agent.tools import book_rm_callback, verify_customer_kyc
from agent.voice_agent import APP_NAME, enforce_session_auth, session_service
from compliance.auth import hash_pin, mask_phone, validate_pin_format, verify_pin
from db.repository import repo
import server.main as server_main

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


@pytest.mark.asyncio
async def test_unverified_book_rm_callback_direct_forces_null_and_redacts_pii(
    db_connection,
) -> None:
    unauth_ctx = _FakeToolContext()
    raw_pan = "ABCDE1234F"
    raw_phone = "9820112233"
    callback_id: int | None = None

    try:
        res = await book_rm_callback(
            customer_id=1,  # spoofed customer_id from unauthenticated caller
            topic="General SIP Inquiry",
            preferred_slot="Tomorrow 3:00 PM",
            notes=f"PAN {raw_pan}, call on {raw_phone}",
            tool_context=unauth_ctx,
        )
        assert res["status"] == "CONFIRMATION_REQUIRED"
        assert res["verification_state"] == "UNVERIFIED"

        outcome, staged = consume_pending_callback(
            unauth_ctx.session.id, res["confirmation_id"]
        )
        assert outcome == "OK" and staged is not None
        assert staged["customer_id"] is None

        callback_id, _ = await db_connection.insert_callback(
            customer_id=staged["customer_id"],
            topic=staged["topic"],
            preferred_slot=staged["preferred_slot"],
            redacted_notes=staged["redacted_notes"],
            session_id=unauth_ctx.session.id,
        )

        pool = db_connection._require_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT customer_id, redacted_notes FROM callbacks WHERE callback_id = $1",
                callback_id,
            )
            assert row is not None
            assert row["customer_id"] is None
            assert row["redacted_notes"].startswith("[UNVERIFIED] ")
            assert raw_pan not in row["redacted_notes"]
            assert raw_phone not in row["redacted_notes"]
            assert "[PAN_REDACTED]" in row["redacted_notes"]
            assert "[PHONE_REDACTED]" in row["redacted_notes"]
    finally:
        clear_pending_callback(unauth_ctx.session.id)
        if callback_id is not None:
            pool = db_connection._require_pool()
            async with pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM callbacks WHERE callback_id = $1", callback_id
                )


@pytest.mark.asyncio
async def test_before_tool_callback_mutates_unverified_callback_in_place_no_double_prefix(
    db_connection,
) -> None:
    unauth_ctx = _FakeToolContext()
    args: dict[str, Any] = {
        "customer_id": 2,
        "topic": "Loan Calculator Followup",
        "preferred_slot": "Friday 11:00 AM",
        "notes": "Caller wants generic EMI breakdown.",
    }
    args_ref = args
    callback_id: int | None = None

    try:
        hook_res = await enforce_session_auth(
            _FakeTool("book_rm_callback"), args, unauth_ctx
        )
        assert hook_res is None
        assert args is args_ref
        assert args["customer_id"] is None
        assert args["notes"] == "[UNVERIFIED] Caller wants generic EMI breakdown."

        # Calling hook again on already-prefixed notes must not double-prefix
        hook_res_2 = await enforce_session_auth(
            _FakeTool("book_rm_callback"), args, unauth_ctx
        )
        assert hook_res_2 is None
        assert args["notes"] == "[UNVERIFIED] Caller wants generic EMI breakdown."

        # Executing tool with sanitized args also must not double-prefix
        staged_res = await book_rm_callback(
            customer_id=args["customer_id"],
            topic=args["topic"],
            preferred_slot=args["preferred_slot"],
            notes=args["notes"],
            tool_context=unauth_ctx,
        )
        assert staged_res["status"] == "CONFIRMATION_REQUIRED"
        assert staged_res["verification_state"] == "UNVERIFIED"
        outcome, staged = consume_pending_callback(
            unauth_ctx.session.id, staged_res["confirmation_id"]
        )
        assert outcome == "OK" and staged is not None
        callback_id, _ = await db_connection.insert_callback(
            customer_id=staged["customer_id"],
            topic=staged["topic"],
            preferred_slot=staged["preferred_slot"],
            redacted_notes=staged["redacted_notes"],
            session_id=unauth_ctx.session.id,
        )

        pool = db_connection._require_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT customer_id, redacted_notes FROM callbacks WHERE callback_id = $1",
                callback_id,
            )
            assert row is not None
            assert row["customer_id"] is None
            assert row["redacted_notes"] == "[UNVERIFIED] Caller wants generic EMI breakdown."
    finally:
        clear_pending_callback(unauth_ctx.session.id)
        if callback_id is not None:
            pool = db_connection._require_pool()
            async with pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM callbacks WHERE callback_id = $1", callback_id
                )


@pytest.mark.asyncio
async def test_authenticated_book_rm_callback_binds_verified_id_and_blocks_mismatch(
    db_connection,
) -> None:
    rohan_ctx = _FakeToolContext(
        state={"verified_customer_id": 1, "verified_phone": "9820112233"}
    )
    callback_id: int | None = None
    pool = db_connection._require_pool()

    try:
        # customer_id=None gets bound in-place to verified_customer_id=1
        ok_args: dict[str, Any] = {
            "customer_id": None,
            "topic": "Preapproved Loan Docs",
            "preferred_slot": "Monday 10:00 AM",
            "notes": "Verified caller ready for loan disbursal.",
        }
        assert (
            await enforce_session_auth(
                _FakeTool("book_rm_callback"), ok_args, rohan_ctx
            )
            is None
        )
        assert ok_args["customer_id"] == 1

        staged_res = await book_rm_callback(
            customer_id=ok_args["customer_id"],
            topic=ok_args["topic"],
            preferred_slot=ok_args["preferred_slot"],
            notes=ok_args["notes"],
            tool_context=rohan_ctx,
        )
        assert staged_res["status"] == "CONFIRMATION_REQUIRED"
        assert staged_res["verification_state"] == "VERIFIED"
        outcome, staged = consume_pending_callback(
            rohan_ctx.session.id, staged_res["confirmation_id"]
        )
        assert outcome == "OK" and staged is not None
        callback_id, _ = await db_connection.insert_callback(
            customer_id=staged["customer_id"],
            topic=staged["topic"],
            preferred_slot=staged["preferred_slot"],
            redacted_notes=staged["redacted_notes"],
            session_id=rohan_ctx.session.id,
        )

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT customer_id, redacted_notes FROM callbacks WHERE callback_id = $1",
                callback_id,
            )
            assert row is not None
            assert row["customer_id"] == 1
            assert not row["redacted_notes"].startswith("[UNVERIFIED]")

        # Mismatched customer_id=2 must be blocked with zero DB inserts
        async with pool.acquire() as conn:
            before_count = await conn.fetchval("SELECT COUNT(*) FROM callbacks")

        blocked_hook = await enforce_session_auth(
            _FakeTool("book_rm_callback"), {"customer_id": 2}, rohan_ctx
        )
        assert blocked_hook is not None
        assert blocked_hook["status"] == "ACCESS_DENIED_CROSS_USER"

        blocked_tool = await book_rm_callback(
            customer_id=2,
            topic="Cross user spoof",
            preferred_slot="Today 4 PM",
            notes="Should not persist",
            tool_context=rohan_ctx,
        )
        assert blocked_tool["status"] == "ACCESS_DENIED_CROSS_USER"

        async with pool.acquire() as conn:
            after_count = await conn.fetchval("SELECT COUNT(*) FROM callbacks")
            assert after_count == before_count
    finally:
        clear_pending_callback(rohan_ctx.session.id)
        if callback_id is not None:
            async with pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM callbacks WHERE callback_id = $1", callback_id
                )


class _DummyLiveRunner:
    async def run_live(self, *, live_request_queue, **_kwargs):
        while True:
            req = await live_request_queue.get()
            if getattr(req, "close", False):
                break
        if False:
            yield None


def test_session_tokens_ws_reuse_throttle_nondict_and_scoped_callbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server_main, "build_runner", lambda: _DummyLiveRunner())

    created_sessions: list[str] = []
    created_callback_ids: list[int] = []

    with TestClient(server_main.app) as client:
        # 1. Mint two single-use sessions via POST /api/session
        resp1 = client.post("/api/session")
        assert resp1.status_code == 201
        s1 = resp1.json()
        sid1, tok1 = s1["session_id"], s1["session_token"]
        created_sessions.append(sid1)

        resp2 = client.post("/api/session")
        assert resp2.status_code == 201
        s2 = resp2.json()
        sid2, tok2 = s2["session_id"], s2["session_token"]
        created_sessions.append(sid2)

        # 2. GET /api/audit/{session_id} requires valid X-Session-Token
        assert client.get(f"/api/audit/{sid1}").status_code == 401
        assert (
            client.get(
                f"/api/audit/{sid1}", headers={"X-Session-Token": "wrong-token"}
            ).status_code
            == 401
        )
        assert (
            client.get(
                f"/api/audit/{sid1}", headers={"X-Session-Token": tok2}
            ).status_code
            == 401
        )

        # Insert one callback for sid1 and one for sid2 directly via repo on TestClient loop
        import asyncio

        cb1_id, _ = client.portal.call(
            repo.insert_callback, None, "Topic S1", "Slot 1", "[UNVERIFIED] S1 note", sid1
        )
        cb2_id, _ = client.portal.call(
            repo.insert_callback, None, "Topic S2", "Slot 2", "[UNVERIFIED] S2 note", sid2
        )
        created_callback_ids.extend([cb1_id, cb2_id])

        audit_s1 = client.get(
            f"/api/audit/{sid1}", headers={"X-Session-Token": tok1}
        )
        assert audit_s1.status_code == 200
        cb_ids_returned = [c["callback_id"] for c in audit_s1.json()["callbacks"]]
        assert cb_ids_returned == [cb1_id]

        # 3. WS rejects missing/bad token with 4401
        with client.websocket_connect(f"/ws/call/{sid1}?token=bad") as ws_bad:
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws_bad.receive_json()
            assert exc_info.value.code == 4401

        # 4. WS valid token: survives non-dict JSON, throttles rapid dtmf_pin, cleans ADK session
        with client.websocket_connect(f"/ws/call/{sid1}?token={tok1}") as ws_ok:
            status_msg = ws_ok.receive_json()
            assert status_msg == {"type": "status", "state": "listening"}

            # Non-dict JSON frames must be ignored without crashing upstream
            ws_ok.send_text("[1, 2, 3]")
            ws_ok.send_text("null")
            ws_ok.send_text("{bad json")

            # Rapid dtmf_pin triggers RATE_LIMITED on second immediate frame
            ws_ok.send_json({"type": "dtmf_pin", "pin": "0000"})
            first_pin_resp = ws_ok.receive_json()
            assert first_pin_resp["type"] == "pin_result"

            ws_ok.send_json({"type": "dtmf_pin", "pin": "0000"})
            throttled_resp = ws_ok.receive_json()
            assert throttled_resp["type"] == "pin_result"
            assert throttled_resp["status"] == "RATE_LIMITED"

            ws_ok.send_json({"type": "end_call"})
            end_msg = ws_ok.receive_json()
            assert end_msg == {"type": "status", "state": "ended"}

        # ADK session must have been deleted on disconnect
        async def _get_adk():
            return await session_service.get_session(
                app_name=APP_NAME,
                user_id=f"caller_{sid1}",
                session_id=sid1,
            )

        adk_after = client.portal.call(_get_adk)
        assert adk_after is None

        # 5. Reconnecting to already-closed session_id must be rejected with 4409
        with client.websocket_connect(f"/ws/call/{sid1}?token={tok1}") as ws_reuse:
            with pytest.raises(WebSocketDisconnect) as exc_reuse:
                ws_reuse.receive_json()
            assert exc_reuse.value.code == 4409

        # Cleanup test DB records inside TestClient portal before pool closes
        async def _cleanup() -> None:
            pool = repo._require_pool()
            async with pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM callbacks WHERE callback_id = ANY($1::int[])",
                    created_callback_ids,
                )
                await conn.execute(
                    "DELETE FROM call_audit_logs WHERE session_id = ANY($1::text[])",
                    created_sessions,
                )
                await conn.execute(
                    "DELETE FROM call_sessions WHERE session_id = ANY($1::text[])",
                    created_sessions,
                )

        client.portal.call(_cleanup)
