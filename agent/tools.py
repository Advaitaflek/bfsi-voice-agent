from __future__ import annotations

import time
from typing import Any

from compliance.pii_redactor import redact_pii
from db.repository import repo

SEBI_SIP_DISCLOSURE = (
    "Mutual fund investments are subject to market risks; "
    "returns are illustrative and not guaranteed."
)


def _elapsed_ms(start_ts: float) -> int:
    return max(0, int((time.perf_counter() - start_ts) * 1000))


async def verify_customer_kyc(phone: str) -> dict[str, Any]:
    """Normalize caller phone to last 10 digits and enforce KYC status gating."""
    start_ts = time.perf_counter()
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) < 10:
        return {
            "status": "NOT_FOUND",
            "message": "No customer record found.",
            "tool_latency_ms": _elapsed_ms(start_ts),
        }

    normalized_phone = digits[-10:]
    customer = await repo.get_customer_by_phone(normalized_phone)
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
    customer_id: int | None, topic: str, preferred_slot: str, notes: str
) -> dict[str, Any]:
    """Redact PII from callback notes and topic before persisting to PostgreSQL."""
    start_ts = time.perf_counter()
    redacted_notes = redact_pii(notes).redacted_text
    redacted_topic = redact_pii(topic).redacted_text
    callback_id = await repo.insert_callback(
        customer_id=customer_id,
        topic=redacted_topic,
        preferred_slot=preferred_slot,
        redacted_notes=redacted_notes,
    )
    return {
        "status": "BOOKED",
        "callback_id": callback_id,
        "preferred_slot": preferred_slot,
        "tool_latency_ms": _elapsed_ms(start_ts),
    }
