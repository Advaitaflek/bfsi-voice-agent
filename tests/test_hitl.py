from __future__ import annotations

from dataclasses import dataclass, field
import os
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest
import pytest_asyncio

from agent.hitl import (
    _PENDING_CALLBACKS,
    clear_pending_callback,
    consume_pending_callback,
    peek_pending_callback,
    stage_pending_callback,
)
from agent.tools import book_rm_callback, cancel_rm_callback
from agent.voice_agent import APP_NAME, enforce_session_auth, session_service
import server.main as server_main

DEFAULT_DSN = os.getenv(
    "DATABASE_URL",
    "postgresql://bfsi_user:bfsi_pass@localhost:5433/bfsi_voice",
)


@dataclass
class _FakeSession:
    id: str


@dataclass
class _FakeToolContext:
    session: _FakeSession
    state: dict[str, Any] = field(default_factory=dict)


@dataclass
class _FakeTool:
    name: str


@pytest_asyncio.fixture
async def db_connection():
    await server_main.repo.connect(DEFAULT_DSN)
    yield server_main.repo
    await server_main.repo.close()


class _RecordingLiveRunner:
    def __init__(self) -> None:
        self.received_texts: list[str] = []

    async def run_live(self, *, live_request_queue, **_kwargs):
        while True:
            req = await live_request_queue.get()
            if getattr(req, "close", False):
                break
            content = getattr(req, "content", None)
            if content and getattr(content, "parts", None):
                for part in content.parts:
                    text = getattr(part, "text", None)
                    if text:
                        self.received_texts.append(text)
        if False:
            yield None


def test_hitl_staging_single_use_overwrite_and_expiry(monkeypatch) -> None:
    session_id = "hitl_unit_sess"
    clear_pending_callback(session_id)
    try:
        first = stage_pending_callback(session_id, {"topic": "SIP"}, ttl_sec=120)
        assert peek_pending_callback(session_id) is not None

        # Overwriting with a newer request invalidates the older confirmation_id
        second = stage_pending_callback(session_id, {"topic": "Home Loan"}, ttl_sec=120)
        status_old, payload_old = consume_pending_callback(
            session_id, first["confirmation_id"]
        )
        assert status_old == "INVALID"
        assert payload_old is None

        # Confirming current ID succeeds once, then replay returns INVALID
        status_ok, payload_ok = consume_pending_callback(
            session_id, second["confirmation_id"]
        )
        assert status_ok == "OK"
        assert payload_ok is not None
        assert payload_ok["topic"] == "Home Loan"

        replay_status, replay_payload = consume_pending_callback(
            session_id, second["confirmation_id"]
        )
        assert replay_status == "INVALID"
        assert replay_payload is None

        # Expired TTL returns EXPIRED and clears entry
        now_val = [1000.0]
        monkeypatch.setattr("agent.hitl.time.monotonic", lambda: now_val[0])
        expiring = stage_pending_callback(session_id, {"topic": "Expired"}, ttl_sec=10)
        now_val[0] = 1015.0
        assert peek_pending_callback(session_id) is None
        exp_status, exp_payload = consume_pending_callback(
            session_id, expiring["confirmation_id"]
        )
        assert exp_status == "EXPIRED"
        assert exp_payload is None
    finally:
        clear_pending_callback(session_id)


@pytest.mark.asyncio
async def test_book_rm_callback_stages_without_db_insert_and_requires_session(
    db_connection,
) -> None:
    session_id = "hitl_no_direct_write_sess"
    ctx = _FakeToolContext(
        session=_FakeSession(id=session_id),
        state={"session_id": session_id},
    )
    pool = db_connection._require_pool()

    try:
        missing = await book_rm_callback(
            customer_id=None,
            topic="SIP",
            preferred_slot="Tomorrow 10 AM",
            notes="No session test",
            tool_context=None,
        )
        assert missing["status"] == "MISSING_SESSION"

        res = await book_rm_callback(
            customer_id=1,
            topic="Loan Inquiry 9820112233",
            preferred_slot="Tomorrow 2 PM",
            notes="PAN ABCDE1234F",
            tool_context=ctx,
        )
        assert res["status"] == "CONFIRMATION_REQUIRED"
        assert res["verification_state"] == "UNVERIFIED"
        assert "9820112233" not in res["topic"]
        assert "[PHONE_REDACTED]" in res["topic"]

        async with pool.acquire() as conn:
            row_count = await conn.fetchval(
                "SELECT COUNT(*) FROM callbacks WHERE session_id = $1", session_id
            )
            assert row_count == 0
    finally:
        clear_pending_callback(session_id)


def test_ws_callback_confirm_commits_once_and_rejects_replay(monkeypatch) -> None:
    dummy_runner = _RecordingLiveRunner()
    monkeypatch.setattr(server_main, "build_runner", lambda: dummy_runner)
    monkeypatch.setenv("DATABASE_URL", DEFAULT_DSN)

    session_id: str | None = None
    try:
        with TestClient(server_main.app) as client:
            sess_resp = client.post("/api/session")
            assert sess_resp.status_code == 201
            session_id = sess_resp.json()["session_id"]
            token = sess_resp.json()["session_token"]

            with client.websocket_connect(
                f"/ws/call/{session_id}?token={token}"
            ) as ws:
                assert ws.receive_json()["type"] == "status"

                staged = stage_pending_callback(
                    session_id,
                    {
                        "customer_id": 1,
                        "topic": "Preapproved Loan",
                        "preferred_slot": "Tomorrow 11 AM",
                        "redacted_notes": "Verified caller ready",
                        "verification_state": "VERIFIED",
                    },
                    ttl_sec=120,
                )

                # Malformed decision & wrong ID must not consume or insert
                ws.send_json(
                    {
                        "type": "callback_confirm",
                        "confirmation_id": staged["confirmation_id"],
                        "decision": "approve",
                    }
                )
                bad_dec = ws.receive_json()
                assert bad_dec["type"] == "callback_confirm_result"
                assert bad_dec["status"] == "INVALID"

                ws.send_json(
                    {
                        "type": "callback_confirm",
                        "confirmation_id": "wrong_id",
                        "decision": "confirm",
                    }
                )
                bad_id = ws.receive_json()
                assert bad_id["type"] == "callback_confirm_result"
                assert bad_id["status"] == "INVALID"

                # Valid confirm inserts 1 row in PostgreSQL
                ws.send_json(
                    {
                        "type": "callback_confirm",
                        "confirmation_id": staged["confirmation_id"],
                        "decision": "confirm",
                    }
                )
                msgs = [ws.receive_json(), ws.receive_json()]
                result_msg = next(m for m in msgs if m["type"] == "callback_confirm_result")
                assert result_msg["status"] == "BOOKED"
                assert isinstance(result_msg["callback_id"], int)
                assert result_msg["deduplicated"] is False

                # Replay with same confirmation_id fails safely with INVALID
                ws.send_json(
                    {
                        "type": "callback_confirm",
                        "confirmation_id": staged["confirmation_id"],
                        "decision": "confirm",
                    }
                )
                replay_msg = ws.receive_json()
                assert replay_msg["type"] == "callback_confirm_result"
                assert replay_msg["status"] == "INVALID"

                # Audit API shows 1 SCHEDULED row for this session
                audit_resp = client.get(
                    f"/api/audit/{session_id}",
                    headers={"X-Session-Token": token},
                )
                assert audit_resp.status_code == 200
                callbacks = audit_resp.json()["callbacks"]
                assert len(callbacks) == 1
                assert callbacks[0]["status"] == "SCHEDULED"
                assert callbacks[0]["callback_id"] == result_msg["callback_id"]

                ws.send_json({"type": "end_call"})

            assert any(
                "[SYSTEM_HITL_NOTICE]" in txt and str(result_msg["callback_id"]) in txt
                for txt in dummy_runner.received_texts
            )
    finally:
        if session_id:
            clear_pending_callback(session_id)
            import asyncio

            async def _cleanup() -> None:
                await server_main.repo.connect(DEFAULT_DSN)
                pool = server_main.repo._require_pool()
                async with pool.acquire() as conn:
                    await conn.execute(
                        "DELETE FROM callbacks WHERE session_id = $1", session_id
                    )
                    await conn.execute(
                        "DELETE FROM call_audit_logs WHERE session_id = $1", session_id
                    )
                    await conn.execute(
                        "DELETE FROM call_sessions WHERE session_id = $1", session_id
                    )
                await server_main.repo.close()

            asyncio.run(_cleanup())


def test_ws_callback_cancel_and_expiry_insert_zero_rows(monkeypatch) -> None:
    dummy_runner = _RecordingLiveRunner()
    monkeypatch.setattr(server_main, "build_runner", lambda: dummy_runner)
    monkeypatch.setenv("DATABASE_URL", DEFAULT_DSN)

    session_id: str | None = None
    try:
        with TestClient(server_main.app) as client:
            sess_resp = client.post("/api/session")
            assert sess_resp.status_code == 201
            session_id = sess_resp.json()["session_id"]
            token = sess_resp.json()["session_token"]

            with client.websocket_connect(
                f"/ws/call/{session_id}?token={token}"
            ) as ws:
                assert ws.receive_json()["type"] == "status"

                # 1. Explicit cancel
                s1 = stage_pending_callback(
                    session_id,
                    {
                        "customer_id": None,
                        "topic": "Mutual Fund SIP",
                        "preferred_slot": "Today 5 PM",
                        "redacted_notes": "[UNVERIFIED] Cancel test",
                        "verification_state": "UNVERIFIED",
                    },
                )
                ws.send_json(
                    {
                        "type": "callback_confirm",
                        "confirmation_id": s1["confirmation_id"],
                        "decision": "cancel",
                    }
                )
                cancel_msgs = [ws.receive_json(), ws.receive_json()]
                cancel_res = next(
                    m for m in cancel_msgs if m["type"] == "callback_confirm_result"
                )
                assert cancel_res["status"] == "CANCELLED"
                assert cancel_res["callback_id"] is None

                # 2. Expired confirmation
                s2 = stage_pending_callback(
                    session_id,
                    {
                        "customer_id": None,
                        "topic": "Home Loan",
                        "preferred_slot": "Tomorrow 4 PM",
                        "redacted_notes": "[UNVERIFIED] Expiry test",
                        "verification_state": "UNVERIFIED",
                    },
                )
                _PENDING_CALLBACKS[session_id]["expires_at"] = time.monotonic() - 1.0
                ws.send_json(
                    {
                        "type": "callback_confirm",
                        "confirmation_id": s2["confirmation_id"],
                        "decision": "confirm",
                    }
                )
                exp_msgs = [ws.receive_json(), ws.receive_json()]
                exp_res = next(
                    m for m in exp_msgs if m["type"] == "callback_confirm_result"
                )
                assert exp_res["status"] == "EXPIRED"
                assert exp_res["callback_id"] is None

                audit_resp = client.get(
                    f"/api/audit/{session_id}",
                    headers={"X-Session-Token": token},
                )
                assert audit_resp.status_code == 200
                assert audit_resp.json()["callbacks"] == []

                ws.send_json({"type": "end_call"})
    finally:
        if session_id:
            clear_pending_callback(session_id)
            import asyncio

            async def _cleanup() -> None:
                await server_main.repo.connect(DEFAULT_DSN)
                pool = server_main.repo._require_pool()
                async with pool.acquire() as conn:
                    await conn.execute(
                        "DELETE FROM call_audit_logs WHERE session_id = $1", session_id
                    )
                    await conn.execute(
                        "DELETE FROM call_sessions WHERE session_id = $1", session_id
                    )
                await server_main.repo.close()

            asyncio.run(_cleanup())


@pytest.mark.asyncio
async def test_cancel_rm_callback_session_scoped_and_allows_rebook(
    db_connection,
) -> None:
    sess_a = "hitl_cancel_sess_a"
    sess_b = "hitl_cancel_sess_b"
    ctx_a = _FakeToolContext(session=_FakeSession(id=sess_a), state={"session_id": sess_a})
    ctx_b = _FakeToolContext(session=_FakeSession(id=sess_b), state={"session_id": sess_b})
    created_ids: list[int] = []
    pool = db_connection._require_pool()

    try:
        cb_a, _ = await db_connection.insert_callback(
            customer_id=1,
            topic="Tax Saving ELSS",
            preferred_slot="Friday 3 PM",
            redacted_notes="Session A callback",
            session_id=sess_a,
        )
        created_ids.append(cb_a)

        # Bad IDs rejected safely in both hook and tool
        bad_hook = await enforce_session_auth(
            _FakeTool("cancel_rm_callback"), {"callback_id": True}, ctx_a
        )
        assert bad_hook is not None and bad_hook["status"] == "INVALID_CALLBACK_ID"

        bad_tool = await cancel_rm_callback(callback_id=-5, tool_context=ctx_a)
        assert bad_tool["status"] == "INVALID_CALLBACK_ID"

        # Session B cannot cancel Session A's callback
        cross_cancel = await cancel_rm_callback(callback_id=cb_a, tool_context=ctx_b)
        assert cross_cancel["status"] == "NOT_FOUND"

        async with pool.acquire() as conn:
            still_sched = await conn.fetchval(
                "SELECT status FROM callbacks WHERE callback_id = $1", cb_a
            )
            assert still_sched == "SCHEDULED"

        # Session A can soft-cancel its own callback
        ok_cancel = await cancel_rm_callback(callback_id=cb_a, tool_context=ctx_a)
        assert ok_cancel["status"] == "CANCELLED"
        assert ok_cancel["callback_id"] == cb_a
        assert ok_cancel["cancelled_at"] is not None

        # Repeating cancel returns NOT_FOUND
        second_cancel = await cancel_rm_callback(callback_id=cb_a, tool_context=ctx_a)
        assert second_cancel["status"] == "NOT_FOUND"

        # Re-booking identical topic + slot within 60s creates a new SCHEDULED row
        cb_rebook, deduped = await db_connection.insert_callback(
            customer_id=1,
            topic="Tax Saving ELSS",
            preferred_slot="Friday 3 PM",
            redacted_notes="Rebooked after cancel",
            session_id=sess_a,
        )
        created_ids.append(cb_rebook)
        assert deduped is False
        assert cb_rebook != cb_a

        audit_a = await db_connection.get_session_audit(sess_a)
        by_id = {c["callback_id"]: c for c in audit_a["callbacks"]}
        assert by_id[cb_a]["status"] == "CANCELLED"
        assert by_id[cb_a]["cancelled_at"] is not None
        assert by_id[cb_rebook]["status"] == "SCHEDULED"
        assert by_id[cb_rebook]["cancelled_at"] is None
    finally:
        if created_ids:
            async with pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM callbacks WHERE callback_id = ANY($1::int[])",
                    created_ids,
                )
