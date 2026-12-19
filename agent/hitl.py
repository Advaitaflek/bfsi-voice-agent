from __future__ import annotations

import secrets
import time
from typing import Any

# In-memory HITL staging store keyed by session_id.
_PENDING_CALLBACKS: dict[str, dict[str, Any]] = {}


def stage_pending_callback(
    session_id: str,
    payload: dict[str, Any],
    ttl_sec: int = 120,
) -> dict[str, Any]:
    """Stage a single-use pending callback confirmation for session_id."""
    confirmation_id = secrets.token_hex(6)
    record = {
        **payload,
        "session_id": session_id,
        "confirmation_id": confirmation_id,
        "expires_at": time.monotonic() + max(1, int(ttl_sec)),
        "ttl_sec": max(1, int(ttl_sec)),
    }
    _PENDING_CALLBACKS[session_id] = record
    return dict(record)


def peek_pending_callback(session_id: str) -> dict[str, Any] | None:
    """Return the active pending callback for session_id without consuming it."""
    record = _PENDING_CALLBACKS.get(session_id)
    if record is None:
        return None
    if time.monotonic() > float(record["expires_at"]):
        return None
    return dict(record)


def consume_pending_callback(
    session_id: str,
    confirmation_id: str,
) -> tuple[str, dict[str, Any] | None]:
    """Atomically pop and validate a pending callback confirmation."""
    if not session_id or not confirmation_id:
        return "INVALID", None
    record = _PENDING_CALLBACKS.get(session_id)
    if record is None:
        return "INVALID", None
    if record.get("confirmation_id") != confirmation_id:
        return "INVALID", None
    _PENDING_CALLBACKS.pop(session_id, None)
    if time.monotonic() > float(record["expires_at"]):
        return "EXPIRED", None
    return "OK", dict(record)


def clear_pending_callback(session_id: str) -> None:
    """Discard any staged callback confirmation for session_id."""
    _PENDING_CALLBACKS.pop(session_id, None)
