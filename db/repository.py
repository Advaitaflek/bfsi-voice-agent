from __future__ import annotations

from typing import Any

import asyncpg


class DatabaseRepository:
    """Async PostgreSQL repository backed by an asyncpg connection pool."""

    def __init__(self) -> None:
        self._pool: asyncpg.Pool | None = None

    def _require_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("DatabaseRepository is not connected. Call connect() first.")
        return self._pool

    async def connect(self, dsn: str) -> None:
        """Initialize the asyncpg connection pool."""
        if self._pool is None:
            self._pool = await asyncpg.create_pool(dsn=dsn, min_size=1, max_size=10)

    async def close(self) -> None:
        """Close the asyncpg connection pool cleanly."""
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def get_customer_by_phone(self, phone: str) -> dict[str, Any] | None:
        """Fetch a customer profile by 10-digit phone number."""
        pool = self._require_pool()
        query = """
            SELECT customer_id, full_name, phone, pan_last4, kyc_status,
                   credit_score, existing_sip_inr, preapproved_loan_inr
            FROM customers
            WHERE phone = $1
        """
        async with pool.acquire() as conn:
            row = await conn.fetchrow(query, phone)
        return dict(row) if row is not None else None

    async def insert_callback(
        self,
        customer_id: int | None,
        topic: str,
        preferred_slot: str,
        redacted_notes: str,
    ) -> int:
        """Insert a PII-redacted RM callback record and return its callback_id."""
        pool = self._require_pool()
        query = """
            INSERT INTO callbacks (customer_id, topic, preferred_slot, redacted_notes)
            VALUES ($1, $2, $3, $4)
            RETURNING callback_id
        """
        async with pool.acquire() as conn:
            callback_id = await conn.fetchval(
                query, customer_id, topic, preferred_slot, redacted_notes
            )
        return int(callback_id)

    async def insert_audit_log(
        self,
        session_id: str,
        speaker: str,
        raw_redacted_text: str,
        pii_detected_types: list[str],
        compliance_status: str,
        ttfa_ms: int | None = None,
        is_barge_in: bool = False,
        tool_called: str | None = None,
    ) -> dict[str, Any]:
        """Insert a turn audit log row and return its serialized dictionary."""
        pool = self._require_pool()
        query = """
            INSERT INTO call_audit_logs (
                session_id, speaker, raw_redacted_text, pii_detected_types,
                compliance_status, ttfa_ms, is_barge_in, tool_called
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            RETURNING log_id, session_id, speaker, raw_redacted_text,
                      pii_detected_types, compliance_status, ttfa_ms,
                      is_barge_in, tool_called, created_at
        """
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                query,
                session_id,
                speaker,
                raw_redacted_text,
                pii_detected_types,
                compliance_status,
                ttfa_ms,
                is_barge_in,
                tool_called,
            )
        return _serialize_row(row)

    async def get_session_audit(self, session_id: str) -> dict[str, Any]:
        """Return all audit logs for a session along with recent callback entries."""
        pool = self._require_pool()
        logs_query = """
            SELECT log_id, session_id, speaker, raw_redacted_text,
                   pii_detected_types, compliance_status, ttfa_ms,
                   is_barge_in, tool_called, created_at
            FROM call_audit_logs
            WHERE session_id = $1
            ORDER BY log_id ASC
        """
        callbacks_query = """
            SELECT cb.callback_id, cb.customer_id, c.full_name, cb.topic,
                   cb.preferred_slot, cb.redacted_notes, cb.created_at
            FROM callbacks cb
            LEFT JOIN customers c ON cb.customer_id = c.customer_id
            ORDER BY cb.callback_id DESC
            LIMIT 25
        """
        async with pool.acquire() as conn:
            log_rows = await conn.fetch(logs_query, session_id)
            callback_rows = await conn.fetch(callbacks_query)
        return {
            "session_id": session_id,
            "logs": [_serialize_row(r) for r in log_rows],
            "callbacks": [_serialize_row(r) for r in callback_rows],
        }

    async def get_cortex_summary(self) -> dict[str, Any]:
        """Aggregate top-bar Cortex-Lite telemetry metrics across all sessions."""
        pool = self._require_pool()
        query = """
            SELECT
                COUNT(DISTINCT session_id)::INT AS total_sessions,
                COALESCE(ROUND(AVG(ttfa_ms))::INT, 0) AS avg_ttfa_ms,
                COALESCE(SUM(CASE WHEN is_barge_in THEN 1 ELSE 0 END), 0)::INT AS total_barge_ins,
                COUNT(*)::INT AS total_logs,
                COALESCE(
                    SUM(CASE WHEN compliance_status != 'VIOLATION_GUARANTEED_RETURN' THEN 1 ELSE 0 END),
                    0
                )::INT AS passed_logs
            FROM call_audit_logs
        """
        async with pool.acquire() as conn:
            row = await conn.fetchrow(query)
        total_logs = int(row["total_logs"]) if row is not None else 0
        passed_logs = int(row["passed_logs"]) if row is not None else 0
        pass_rate = round((passed_logs / total_logs) * 100.0, 2) if total_logs > 0 else 100.0
        return {
            "total_sessions": int(row["total_sessions"]) if row is not None else 0,
            "avg_ttfa_ms": int(row["avg_ttfa_ms"]) if row is not None else 0,
            "total_barge_ins": int(row["total_barge_ins"]) if row is not None else 0,
            "compliance_pass_rate": pass_rate,
        }


def _serialize_row(row: asyncpg.Record) -> dict[str, Any]:
    data = dict(row)
    if "created_at" in data and data["created_at"] is not None:
        data["created_at"] = data["created_at"].isoformat()
    if "pii_detected_types" in data and data["pii_detected_types"] is not None:
        data["pii_detected_types"] = list(data["pii_detected_types"])
    return data


repo = DatabaseRepository()
