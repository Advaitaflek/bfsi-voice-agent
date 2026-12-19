from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from typing import Any

_PIN_REGEX = re.compile(r"^\d{4}$")
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32

# Authoritative server-side session auth registry keyed by session_id.
# Synchronized with ADK ToolContext.state so live updates from WebSocket DTMF
# take effect immediately inside an active Runner.run_live() invocation.
_SESSION_AUTH_STORE: dict[str, dict[str, Any]] = {}


def validate_pin_format(pin: str) -> bool:
    """Return True strictly for a 4-digit numeric PIN string."""
    return isinstance(pin, str) and bool(_PIN_REGEX.fullmatch(pin))


def hash_pin(pin: str) -> str:
    """Hash a 4-digit PIN using salted scrypt (scrypt$<salt_hex>$<digest_hex>)."""
    if not validate_pin_format(pin):
        raise ValueError("PIN must be strictly 4 numeric digits.")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        pin.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_pin(pin: str, stored_hash: str) -> bool:
    """Verify a 4-digit PIN against a stored scrypt hash in constant time."""
    if not validate_pin_format(pin) or not isinstance(stored_hash, str):
        return False

    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False

    try:
        salt = bytes.fromhex(parts[1])
        expected = bytes.fromhex(parts[2])
    except ValueError:
        return False

    if not salt or not expected:
        return False

    derived = hashlib.scrypt(
        pin.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=len(expected),
    )
    return hmac.compare_digest(derived, expected)


def mask_phone(phone: str) -> str:
    """Mask all but the last 4 digits of a phone number (e.g., ******2233)."""
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) < 4:
        return "******"
    return f"******{digits[-4:]}"


def parse_customer_id(raw_value: Any) -> tuple[bool, int | None]:
    """Safely parse customer_id, rejecting booleans, floats, and non-numeric strings."""
    if raw_value is None:
        return True, None
    if isinstance(raw_value, (bool, float)):
        return False, None
    if isinstance(raw_value, int):
        return True, raw_value
    if isinstance(raw_value, str):
        stripped = raw_value.strip()
        if not stripped:
            return True, None
        try:
            return True, int(stripped)
        except ValueError:
            return False, None
    return False, None


def get_session_auth_state(session_id: str) -> dict[str, Any]:
    """Return the mutable server-side auth dict for an active session."""
    return _SESSION_AUTH_STORE.setdefault(session_id, {})


def update_session_auth_state(session_id: str, **updates: Any) -> dict[str, Any]:
    """Update server-side auth keys for an active session."""
    state = _SESSION_AUTH_STORE.setdefault(session_id, {})
    for key, value in updates.items():
        if value is None:
            state.pop(key, None)
        else:
            state[key] = value
    return state


def clear_session_auth_state(session_id: str) -> None:
    """Remove volatile session auth state on disconnect."""
    _SESSION_AUTH_STORE.pop(session_id, None)


def sync_tool_context_auth_state(tool_context: Any) -> str | None:
    """Sync authoritative server-side auth state into tool_context.state if session_id matches."""
    session = getattr(tool_context, "session", None)
    session_id = getattr(session, "id", None) if session is not None else None
    if not session_id:
        return None
    server_state = _SESSION_AUTH_STORE.get(session_id)
    if server_state and hasattr(tool_context, "state") and tool_context.state is not None:
        for key in (
            "verified_customer_id",
            "verified_phone",
            "pending_auth_phone",
            "pending_auth_customer_id",
        ):
            if key in server_state:
                tool_context.state[key] = server_state[key]
            elif key in tool_context.state and key in ("pending_auth_phone", "pending_auth_customer_id"):
                # Clear cancelled pending auth markers if server cleared them
                if server_state.get("auth_cleared"):
                    tool_context.state[key] = None
    return session_id
