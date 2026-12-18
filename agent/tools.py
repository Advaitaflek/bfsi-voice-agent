from __future__ import annotations

from datetime import datetime, timezone
import time
from typing import Any

from google.adk.tools import ToolContext

from compliance.auth import (
    mask_phone,
    sync_tool_context_auth_state,
    update_session_auth_state,
)
from compliance.pii_redactor import redact_pii
from db.repository import repo

SEBI_SIP_DISCLOSURE = (
    "Mutual fund investments are subject to market risks; "
    "returns are illustrative and not guaranteed."
)


def _elapsed_ms(start_ts: float) -> int:
    return max(0, int((time.perf_counter() - start_ts) * 1000))


def normalize_phone(phone: str) -> str:
    """Normalize a phone string to its trailing 10 digits, or empty string if shorter."""
    digits = "".join(ch for ch in str(phone) if ch.isdigit())
    if len(digits) < 10:
        return ""
    return digits[-10:]


async def verify_customer_kyc(phone: str, tool_context: ToolContext) -> dict[str, Any]:
    """Enforce DTMF PIN auth and session-bound KYC lookup without exposing PINs."""
    start_ts = time.perf_counter()
    session_id = sync_tool_context_auth_state(tool_context)

    normalized_phone = normalize_phone(phone)
    if not normalized_phone:
        return {
            "status": "NOT_FOUND",
            "message": "No customer record found.",
            "tool_latency_ms": _elapsed_ms(start_ts),
        }

    verified_cid = tool_context.state.get("verified_customer_id")
    verified_phone = tool_context.state.get("verified_phone")

    if verified_cid is not None:
        if verified_phone != normalized_phone:
            return {
                "status": "ACCESS_DENIED_CROSS_USER",
                "message": (
                    "This session is already verified for another customer. "
                    "Cross-account access is blocked."
                ),
                "tool_latency_ms": _elapsed_ms(start_ts),
            }

        customer = await repo.get_customer_by_id(int(verified_cid))
        if customer is None:
            return {
                "status": "NOT_FOUND",
                "message": "No customer record found.",
                "tool_latency_ms": _elapsed_ms(start_ts),
            }

        if customer["kyc_status"] != "VERIFIED":
            return {
                "status": customer["kyc_status"],
                "customer_id": customer["customer_id"],
                "full_name": customer["full_name"],
                "restricted": True,
                "tool_latency_ms": _elapsed_ms(start_ts),
            }

        return {
            "status": "VERIFIED",
            "customer_id": customer["customer_id"],
            "full_name": customer["full_name"],
            "phone": customer["phone"],
            "pan_last4": customer["pan_last4"],
            "credit_score": customer["credit_score"],
            "existing_sip_inr": customer["existing_sip_inr"],
            "preapproved_loan_inr": customer["preapproved_loan_inr"],
            "restricted": False,
            "tool_latency_ms": _elapsed_ms(start_ts),
        }

    auth_state = await repo.get_customer_auth_state(normalized_phone)
    if auth_state is None:
        return {
            "status": "NOT_FOUND",
            "message": "No customer record found.",
            "tool_latency_ms": _elapsed_ms(start_ts),
        }

    locked_until = auth_state.get("locked_until")
    failed_attempts = int(auth_state.get("failed_auth_attempts", 0))
    if locked_until is not None:
        if locked_until > datetime.now(timezone.utc):
            return {
                "status": "ACCOUNT_LOCKED",
                "locked_until": locked_until.isoformat(),
                "message": (
                    "Account temporarily locked due to failed PIN attempts. "
                    "Offer generic calculators or an RM callback."
                ),
                "tool_latency_ms": _elapsed_ms(start_ts),
            }
        await repo.reset_failed_pin_attempts(int(auth_state["customer_id"]))
        failed_attempts = 0

    tool_context.state["pending_auth_phone"] = normalized_phone
    tool_context.state["pending_auth_customer_id"] = int(auth_state["customer_id"])
    if session_id:
        update_session_auth_state(
            session_id,
            pending_auth_phone=normalized_phone,
            pending_auth_customer_id=int(auth_state["customer_id"]),
            auth_cleared=None,
        )

    return {
        "status": "PIN_REQUIRED",
        "masked_phone": mask_phone(normalized_phone),
        "full_name": auth_state["full_name"],
        "attempts_remaining": max(0, 3 - failed_attempts),
        "message": (
            "Ask the caller to enter their 4-digit PIN using the on-screen secure keypad. "
            "Tell them NOT to speak the PIN aloud."
        ),
        "tool_latency_ms": _elapsed_ms(start_ts),
    }


def _sip_future_value(monthly_amount: int, annual_rate: float, tenure_months: int) -> float:
    monthly_rate = annual_rate / 12.0
    factor = ((1.0 + monthly_rate) ** tenure_months - 1.0) / monthly_rate
    return monthly_amount * factor * (1.0 + monthly_rate)


async def calculate_sip_or_loan_plan(
    product_type: str, amount_inr: int, tenure_months: int
) -> dict[str, Any]:
    """Deterministically compute reducing-balance Loan EMI (11.5% p.a.) or SIP corpus range."""
    start_ts = time.perf_counter()
    if amount_inr <= 0:
        raise ValueError("amount_inr must be a positive integer.")
    if tenure_months <= 0:
        raise ValueError("tenure_months must be a positive integer.")

    normalized_type = product_type.strip().upper()
    if normalized_type == "LOAN":
        monthly_rate = 0.115 / 12.0
        growth = (1.0 + monthly_rate) ** tenure_months
        emi = amount_inr * monthly_rate * growth / (growth - 1.0)
        total_payment = round(emi * tenure_months, 2)
        total_interest = round(total_payment - amount_inr, 2)
        return {
            "product_type": "LOAN",
            "principal_inr": amount_inr,
            "tenure_months": tenure_months,
            "annual_interest_rate_pct": 11.5,
            "monthly_emi_inr": round(emi, 2),
            "total_payment_inr": total_payment,
            "total_interest_inr": total_interest,
            "tool_latency_ms": _elapsed_ms(start_ts),
        }

    if normalized_type == "SIP":
        return {
            "product_type": "SIP",
            "monthly_sip_inr": amount_inr,
            "tenure_months": tenure_months,
            "total_invested_inr": amount_inr * tenure_months,
            "illustrative_corpus_10_pct_inr": round(
                _sip_future_value(amount_inr, 0.10, tenure_months), 2
            ),
            "illustrative_corpus_12_pct_inr": round(
                _sip_future_value(amount_inr, 0.12, tenure_months), 2
            ),
            "disclosure": SEBI_SIP_DISCLOSURE,
            "tool_latency_ms": _elapsed_ms(start_ts),
        }

    raise ValueError("product_type must be either 'SIP' or 'LOAN'.")


async def book_rm_callback(
    customer_id: int | None,
    topic: str,
    preferred_slot: str,
    notes: str,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Redact PII first, then enforce session-bound isolation before saving RM callback."""
    start_ts = time.perf_counter()
    verified_cid: int | None = None
    if tool_context is not None:
        sync_tool_context_auth_state(tool_context)
        raw_verified_cid = tool_context.state.get("verified_customer_id")
        if raw_verified_cid is not None:
            verified_cid = int(raw_verified_cid)

    redacted_notes = redact_pii(notes).redacted_text.strip()
    redacted_topic = redact_pii(topic).redacted_text

    if verified_cid is None:
        effective_customer_id: int | None = None
        verification_state = "UNVERIFIED"
        if not redacted_notes.startswith("[UNVERIFIED]"):
            final_notes = f"[UNVERIFIED] {redacted_notes}".strip()
        else:
            final_notes = redacted_notes
    else:
        if customer_id is not None and int(customer_id) != verified_cid:
            return {
                "status": "ACCESS_DENIED_CROSS_USER",
                "message": (
                    "This session is already verified for another customer. "
                    "Cross-account callback booking is blocked."
                ),
                "tool_latency_ms": _elapsed_ms(start_ts),
            }
        effective_customer_id = verified_cid
        verification_state = "VERIFIED"
        final_notes = redacted_notes

    callback_id = await repo.insert_callback(
        customer_id=effective_customer_id,
        topic=redacted_topic,
        preferred_slot=preferred_slot,
        redacted_notes=final_notes,
    )
    return {
        "status": "BOOKED",
        "callback_id": callback_id,
        "preferred_slot": preferred_slot,
        "verification_state": verification_state,
        "tool_latency_ms": _elapsed_ms(start_ts),
    }
