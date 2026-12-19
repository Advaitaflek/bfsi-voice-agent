from __future__ import annotations

import asyncio
import logging
from typing import Any

import asyncpg

from compliance.auth import hash_pin

logger = logging.getLogger(__name__)

_DEMO_PINS: dict[str, str] = {
    "9820112233": "1408",  # Rohan Kulkarni
    "9819445566": "2509",  # Priya Nair
    "9765001122": "3610",  # Amitabh Deshmukh
}


class DatabaseRepository:
    """Async PostgreSQL repository backed by an asyncpg connection pool."""

    def __init__(self) -> None:
        self._pool: asyncpg.Pool | None = None

    def _require_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("DatabaseRepository is not connected. Call connect() first.")
        return self._pool

    async def connect(
        self, dsn: str, max_attempts: int = 3, retry_delay_sec: float = 1.0
    ) -> None:
        """Initialize the asyncpg pool with bounded retries and run idempotent migrations."""
        if self._pool is not None:
            return

        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                self._pool = await asyncpg.create_pool(
                    dsn=dsn,
                    min_size=1,
                    max_size=10,
                    command_timeout=10.0,
                )
                break
            except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError) as exc:
                last_exc = exc
                logger.warning(
                    "Database connect attempt %s/%s failed: %s",
                    attempt,
                    max_attempts,
                    type(exc).__name__,
                )
                if attempt < max_attempts:
                    await asyncio.sleep(retry_delay_sec)

        if self._pool is None:
            assert last_exc is not None
            raise last_exc

        await self._run_migrations()

    async def _run_migrations(self) -> None:
        pool = self._require_pool()
        migration_sql = """
            CREATE TABLE IF NOT EXISTS call_sessions (
                session_id VARCHAR(64) PRIMARY KEY,
                started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                ended_at TIMESTAMPTZ,
                duration_sec INT,
                total_turns INT NOT NULL DEFAULT 0,
                barge_in_count INT NOT NULL DEFAULT 0,
                tool_calls_count INT NOT NULL DEFAULT 0,
                compliance_violations INT NOT NULL DEFAULT 0
            );
            ALTER TABLE call_audit_logs ADD COLUMN IF NOT EXISTS server_ttfa_ms INT;
            ALTER TABLE call_audit_logs ADD COLUMN IF NOT EXISTS client_ttfa_ms INT;
            ALTER TABLE call_audit_logs ADD COLUMN IF NOT EXISTS tool_latency_ms INT;
            ALTER TABLE call_audit_logs ADD COLUMN IF NOT EXISTS barge_in_flush_ms INT;
            ALTER TABLE call_audit_logs ADD COLUMN IF NOT EXISTS turn_id INT;

            ALTER TABLE callbacks ADD COLUMN IF NOT EXISTS session_id VARCHAR(64);
            ALTER TABLE callbacks ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'SCHEDULED';
            ALTER TABLE callbacks ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ;
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1
                    FROM pg_constraint
                    WHERE conname = 'callbacks_status_check'
                      AND conrelid = 'callbacks'::regclass
                ) THEN
                    ALTER TABLE callbacks
                        ADD CONSTRAINT callbacks_status_check
                        CHECK (status IN ('SCHEDULED', 'CANCELLED'));
                END IF;
            END
            $$;
            CREATE INDEX IF NOT EXISTS idx_audit_turn_id
                ON call_audit_logs(session_id, turn_id, log_id);
            CREATE INDEX IF NOT EXISTS idx_callbacks_session_id
                ON callbacks(session_id, callback_id);

            ALTER TABLE customers ADD COLUMN IF NOT EXISTS pin_hash TEXT;
            ALTER TABLE customers ADD COLUMN IF NOT EXISTS failed_auth_attempts INT NOT NULL DEFAULT 0;
            ALTER TABLE customers ADD COLUMN IF NOT EXISTS locked_until TIMESTAMPTZ;

            DO $$
            DECLARE
                c_name TEXT;
            BEGIN
                FOR c_name IN
                    SELECT conname
                    FROM pg_constraint
                    WHERE conrelid = 'call_audit_logs'::regclass
                      AND contype = 'c'
                      AND pg_get_constraintdef(oid) ILIKE '%compliance_status%'
                LOOP
                    EXECUTE format('ALTER TABLE call_audit_logs DROP CONSTRAINT %I', c_name);
                END LOOP;

                ALTER TABLE call_audit_logs
                    ADD CONSTRAINT call_audit_logs_compliance_status_check
                    CHECK (
                        compliance_status IN (
                            'COMPLIANT',
                            'PII_MASKED',
                            'VIOLATION_GUARANTEED_RETURN',
                            'AUTH_BLOCKED'
                        )
                    );
            END $$;
        """
        async with pool.acquire() as conn:
            await conn.execute(migration_sql)
            missing_rows = await conn.fetch(
                "SELECT phone FROM customers WHERE pin_hash IS NULL"
            )
            for row in missing_rows:
                phone = row["phone"]
                demo_pin = _DEMO_PINS.get(phone)
                if demo_pin is None:
                    continue
                pin_digest = await asyncio.to_thread(hash_pin, demo_pin)
                await conn.execute(
                    """
                    UPDATE customers
                    SET pin_hash = $1
                    WHERE phone = $2 AND pin_hash IS NULL
                    """,
                    pin_digest,
                    phone,
                )

    async def close(self) -> None:
        """Close the asyncpg connection pool cleanly."""
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def get_customer_by_phone(self, phone: str) -> dict[str, Any] | None:
        """Fetch a customer profile by 10-digit phone number (never returns pin_hash)."""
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

    async def get_customer_by_id(self, customer_id: int) -> dict[str, Any] | None:
        """Fetch a customer profile by customer_id (never returns pin_hash)."""
        pool = self._require_pool()
        query = """
            SELECT customer_id, full_name, phone, pan_last4, kyc_status,
                   credit_score, existing_sip_inr, preapproved_loan_inr
            FROM customers
            WHERE customer_id = $1
        """
        async with pool.acquire() as conn:
            row = await conn.fetchrow(query, customer_id)
        return dict(row) if row is not None else None

    async def get_customer_auth_state(self, phone: str) -> dict[str, Any] | None:
        """Internal auth lookup returning pin_hash, failed_auth_attempts, and locked_until."""
        pool = self._require_pool()
        query = """
            SELECT customer_id, full_name, phone, kyc_status,
                   pin_hash, failed_auth_attempts, locked_until
            FROM customers
            WHERE phone = $1
        """
        async with pool.acquire() as conn:
            row = await conn.fetchrow(query, phone)
        return dict(row) if row is not None else None

    async def record_failed_pin_attempt(
        self,
        customer_id: int,
        max_attempts: int = 3,
        lockout_minutes: int = 15,
    ) -> dict[str, Any]:
        """Atomically increment failed PIN count and trigger lockout at threshold."""
        pool = self._require_pool()
        query = """
            UPDATE customers
            SET
                failed_auth_attempts = failed_auth_attempts + 1,
                locked_until = CASE
                    WHEN failed_auth_attempts + 1 >= $2
                    THEN NOW() + make_interval(mins => $3)
                    ELSE locked_until
                END
            WHERE customer_id = $1
            RETURNING failed_auth_attempts, locked_until
        """
        async with pool.acquire() as conn:
            row = await conn.fetchrow(query, customer_id, max_attempts, lockout_minutes)
        if row is None:
            return {"attempts_remaining": 0, "locked": True, "locked_until": None}
        failed = int(row["failed_auth_attempts"])
        locked = failed >= max_attempts or row["locked_until"] is not None
        attempts_remaining = max(0, max_attempts - failed)
        locked_until = row["locked_until"].isoformat() if row["locked_until"] is not None else None
        return {
            "failed_auth_attempts": failed,
            "attempts_remaining": attempts_remaining,
            "locked": locked,
            "locked_until": locked_until,
        }

    async def reset_failed_pin_attempts(self, customer_id: int) -> None:
        """Reset failed PIN attempts and clear lockout after successful authentication."""
        pool = self._require_pool()
        query = """
            UPDATE customers
            SET failed_auth_attempts = 0, locked_until = NULL
            WHERE customer_id = $1
        """
        async with pool.acquire() as conn:
            await conn.execute(query, customer_id)

    async def cancel_callback(
        self,
        callback_id: int,
        session_id: str,
    ) -> dict[str, Any] | None:
        """Soft-cancel an active callback scoped strictly to session_id."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE callbacks
                SET status = 'CANCELLED', cancelled_at = NOW()
                WHERE callback_id = $1
                  AND session_id = $2
                  AND status = 'SCHEDULED'
                RETURNING callback_id, customer_id, topic, preferred_slot, status, cancelled_at
                """,
                callback_id,
                session_id,
            )
            return _serialize_row(row) if row is not None else None

    async def insert_callback(
        self,
        customer_id: int | None,
        topic: str,
        preferred_slot: str,
        redacted_notes: str,
        session_id: str | None = None,
    ) -> tuple[int, bool]:
        """Insert a PII-redacted RM callback (deduplicated within 60s per session)."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            if session_id:
                existing_id = await conn.fetchval(
                    """
                    SELECT callback_id
                    FROM callbacks
                    WHERE session_id = $1
                      AND topic = $2
                      AND preferred_slot = $3
                      AND status = 'SCHEDULED'
                      AND created_at >= NOW() - INTERVAL '60 seconds'
                    ORDER BY callback_id DESC
                    LIMIT 1
                    """,
                    session_id,
                    topic,
                    preferred_slot,
                )
                if existing_id is not None:
                    return int(existing_id), True

            callback_id = await conn.fetchval(
                """
                INSERT INTO callbacks (
                    session_id, customer_id, topic, preferred_slot, redacted_notes
                )
                VALUES ($1, $2, $3, $4, $5)
                RETURNING callback_id
                """,
                session_id,
                customer_id,
                topic,
                preferred_slot,
                redacted_notes,
            )
        return int(callback_id), False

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
        server_ttfa_ms: int | None = None,
        client_ttfa_ms: int | None = None,
        tool_latency_ms: int | None = None,
        barge_in_flush_ms: int | None = None,
        turn_id: int | None = None,
    ) -> dict[str, Any]:
        """Insert a turn audit log row and return its serialized dictionary."""
        pool = self._require_pool()
        query = """
            INSERT INTO call_audit_logs (
                session_id, speaker, raw_redacted_text, pii_detected_types,
                compliance_status, ttfa_ms, server_ttfa_ms, client_ttfa_ms,
                tool_latency_ms, barge_in_flush_ms, turn_id, is_barge_in, tool_called
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
            RETURNING log_id, session_id, speaker, raw_redacted_text,
                      pii_detected_types, compliance_status, ttfa_ms,
                      server_ttfa_ms, client_ttfa_ms, tool_latency_ms,
                      barge_in_flush_ms, turn_id, is_barge_in, tool_called, created_at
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
                server_ttfa_ms,
                client_ttfa_ms,
                tool_latency_ms,
                barge_in_flush_ms,
                turn_id,
                is_barge_in,
                tool_called,
            )
        return _serialize_row(row)

    async def upsert_session_start(self, session_id: str) -> None:
        """Record or refresh the start timestamp of a call session."""
        pool = self._require_pool()
        query = """
            INSERT INTO call_sessions (session_id, started_at)
            VALUES ($1, NOW())
            ON CONFLICT (session_id) DO UPDATE
            SET ended_at = NULL
        """
        async with pool.acquire() as conn:
            await conn.execute(query, session_id)

    async def finalize_session(self, session_id: str) -> dict[str, Any] | None:
        """Compute and persist session rollup metrics from call_audit_logs."""
        pool = self._require_pool()
        query = """
            WITH stats AS (
                SELECT
                    COUNT(*)::INT AS total_turns,
                    COALESCE(SUM(CASE WHEN is_barge_in THEN 1 ELSE 0 END), 0)::INT AS barge_in_count,
                    COALESCE(
                        SUM(
                            CASE
                                WHEN tool_called IS NOT NULL AND tool_called <> ''
                                THEN array_length(string_to_array(tool_called, ','), 1)
                                ELSE 0
                            END
                        ),
                        0
                    )::INT AS tool_calls_count,
                    COALESCE(
                        SUM(CASE WHEN compliance_status = 'VIOLATION_GUARANTEED_RETURN' THEN 1 ELSE 0 END),
                        0
                    )::INT AS compliance_violations
                FROM call_audit_logs
                WHERE session_id = $1
            )
            UPDATE call_sessions cs
            SET
                ended_at = NOW(),
                duration_sec = GREATEST(0, EXTRACT(EPOCH FROM (NOW() - cs.started_at))::INT),
                total_turns = stats.total_turns,
                barge_in_count = stats.barge_in_count,
                tool_calls_count = stats.tool_calls_count,
                compliance_violations = stats.compliance_violations
            FROM stats
            WHERE cs.session_id = $1
            RETURNING cs.session_id, cs.started_at, cs.ended_at, cs.duration_sec,
                      cs.total_turns, cs.barge_in_count, cs.tool_calls_count,
                      cs.compliance_violations
        """
        async with pool.acquire() as conn:
            row = await conn.fetchrow(query, session_id)
        return _serialize_row(row) if row is not None else None

    async def attach_client_metrics(
        self,
        session_id: str,
        client_ttfa_ms: int | None = None,
        barge_in_flush_ms: int | None = None,
        turn_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Attach client-perceived TTFA or flush latency strictly to the matching AGENT turn."""
        if turn_id is None or (client_ttfa_ms is None and barge_in_flush_ms is None):
            return None
        pool = self._require_pool()
        query = """
            UPDATE call_audit_logs
            SET
                client_ttfa_ms = COALESCE($3, client_ttfa_ms),
                barge_in_flush_ms = COALESCE($4, barge_in_flush_ms)
            WHERE log_id = (
                SELECT log_id
                FROM call_audit_logs
                WHERE session_id = $1
                  AND turn_id = $2
                  AND speaker = 'AGENT'
                ORDER BY log_id DESC
                LIMIT 1
            )
            RETURNING log_id, session_id, speaker, raw_redacted_text,
                      pii_detected_types, compliance_status, ttfa_ms,
                      server_ttfa_ms, client_ttfa_ms, tool_latency_ms,
                      barge_in_flush_ms, turn_id, is_barge_in, tool_called, created_at
        """
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                query, session_id, turn_id, client_ttfa_ms, barge_in_flush_ms
            )
        return _serialize_row(row) if row is not None else None

    async def get_session_audit(self, session_id: str) -> dict[str, Any]:
        """Return all audit logs and callback entries scoped strictly to session_id."""
        pool = self._require_pool()
        logs_query = """
            SELECT log_id, session_id, speaker, raw_redacted_text,
                   pii_detected_types, compliance_status, ttfa_ms,
                   server_ttfa_ms, client_ttfa_ms, tool_latency_ms,
                   barge_in_flush_ms, turn_id, is_barge_in, tool_called, created_at
            FROM call_audit_logs
            WHERE session_id = $1
            ORDER BY log_id ASC
        """
        callbacks_query = """
            SELECT cb.callback_id, cb.session_id, cb.customer_id, c.full_name, cb.topic,
                   cb.preferred_slot, cb.redacted_notes, cb.status, cb.cancelled_at, cb.created_at
            FROM callbacks cb
            LEFT JOIN customers c ON cb.customer_id = c.customer_id
            WHERE cb.session_id = $1
            ORDER BY cb.callback_id DESC
            LIMIT 25
        """
        async with pool.acquire() as conn:
            log_rows = await conn.fetch(logs_query, session_id)
            callback_rows = await conn.fetch(callbacks_query, session_id)
        return {
            "session_id": session_id,
            "logs": [_serialize_row(r) for r in log_rows],
            "callbacks": [_serialize_row(r) for r in callback_rows],
        }

    async def get_cortex_summary(self) -> dict[str, Any]:
        """Aggregate top-bar Cortex-Lite telemetry metrics including P50/P95 TTFA."""
        pool = self._require_pool()
        query = """
            SELECT
                COUNT(DISTINCT session_id)::INT AS total_sessions,
                COALESCE(
                    ROUND(AVG(COALESCE(client_ttfa_ms, server_ttfa_ms, ttfa_ms)))::INT,
                    0
                ) AS avg_ttfa_ms,
                COALESCE(
                    ROUND(
                        PERCENTILE_CONT(0.50) WITHIN GROUP (
                            ORDER BY COALESCE(client_ttfa_ms, server_ttfa_ms, ttfa_ms)
                        )
                    )::INT,
                    0
                ) AS p50_ttfa_ms,
                COALESCE(
                    ROUND(
                        PERCENTILE_CONT(0.95) WITHIN GROUP (
                            ORDER BY COALESCE(client_ttfa_ms, server_ttfa_ms, ttfa_ms)
                        )
                    )::INT,
                    0
                ) AS p95_ttfa_ms,
                COALESCE(SUM(CASE WHEN is_barge_in THEN 1 ELSE 0 END), 0)::INT AS total_barge_ins,
                COUNT(*)::INT AS total_logs,
                COALESCE(
                    SUM(
                        CASE
                            WHEN compliance_status IN ('COMPLIANT', 'PII_MASKED', 'AUTH_BLOCKED')
                            THEN 1
                            ELSE 0
                        END
                    ),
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
            "p50_ttfa_ms": int(row["p50_ttfa_ms"]) if row is not None else 0,
            "p95_ttfa_ms": int(row["p95_ttfa_ms"]) if row is not None else 0,
            "total_barge_ins": int(row["total_barge_ins"]) if row is not None else 0,
            "compliance_pass_rate": pass_rate,
        }


def _serialize_row(row: asyncpg.Record) -> dict[str, Any]:
    data = dict(row)
    for ts_field in ("created_at", "started_at", "ended_at", "cancelled_at"):
        if ts_field in data and data[ts_field] is not None:
            data[ts_field] = data[ts_field].isoformat()
    if "pii_detected_types" in data and data["pii_detected_types"] is not None:
        data["pii_detected_types"] = list(data["pii_detected_types"])
    return data


repo = DatabaseRepository()
