from __future__ import annotations

from dataclasses import dataclass, field
import os
from typing import Any

import pytest
import pytest_asyncio

from agent.tools import (
    SEBI_SIP_DISCLOSURE,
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
    id: str = "test_tools_session"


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
async def test_verify_customer_kyc_verified(db_connection) -> None:
    ctx = _FakeToolContext(
        state={"verified_customer_id": 1, "verified_phone": "9820112233"}
    )
    res = await verify_customer_kyc("+91-9820112233", ctx)
    assert res["status"] == "VERIFIED"
    assert res["full_name"] == "Rohan Kulkarni"
    assert res["existing_sip_inr"] == 15000
    assert res["preapproved_loan_inr"] == 650000
    assert res["restricted"] is False


@pytest.mark.asyncio
async def test_verify_customer_kyc_pending_restricted(db_connection) -> None:
    ctx = _FakeToolContext(
        state={"verified_customer_id": 2, "verified_phone": "9819445566"}
    )
    res = await verify_customer_kyc("9819445566", ctx)
    assert res["status"] == "PENDING_VIDEO_KYC"
    assert res["full_name"] == "Priya Nair"
    assert res["restricted"] is True
    assert "existing_sip_inr" not in res
    assert "preapproved_loan_inr" not in res


@pytest.mark.asyncio
async def test_verify_customer_kyc_not_found(db_connection) -> None:
    ctx = _FakeToolContext()
    res_unknown = await verify_customer_kyc("9999988888", ctx)
    assert res_unknown["status"] == "NOT_FOUND"

    res_short = await verify_customer_kyc("12345", ctx)
    assert res_short["status"] == "NOT_FOUND"


@pytest.mark.asyncio
async def test_calculate_loan_emi_exact() -> None:
    amount = 500000
    tenure = 36
    res = await calculate_sip_or_loan_plan("LOAN", amount, tenure)

    r = 0.115 / 12.0
    expected_emi = round(amount * r * ((1 + r) ** tenure) / (((1 + r) ** tenure) - 1), 2)

    assert res["product_type"] == "LOAN"
    assert res["annual_interest_rate_pct"] == 11.5
    assert res["monthly_emi_inr"] == expected_emi
    assert res["total_payment_inr"] > amount
    assert res["total_interest_inr"] > 0


@pytest.mark.asyncio
async def test_calculate_sip_illustrative_and_disclosure() -> None:
    res = await calculate_sip_or_loan_plan("sip", 10000, 60)

    assert res["product_type"] == "SIP"
    assert res["total_invested_inr"] == 600000
    assert res["illustrative_corpus_10_pct_inr"] > res["total_invested_inr"]
    assert (
        res["illustrative_corpus_12_pct_inr"]
        > res["illustrative_corpus_10_pct_inr"]
    )
    assert res["disclosure"] == SEBI_SIP_DISCLOSURE


@pytest.mark.asyncio
async def test_calculate_plan_validation_errors() -> None:
    with pytest.raises(ValueError):
        await calculate_sip_or_loan_plan("LOAN", 0, 12)
    with pytest.raises(ValueError):
        await calculate_sip_or_loan_plan("SIP", 5000, -6)
    with pytest.raises(ValueError):
        await calculate_sip_or_loan_plan("CRYPTO", 5000, 12)


@pytest.mark.asyncio
async def test_book_rm_callback_redacts_pii_in_postgres(db_connection) -> None:
    raw_pan = "ABCDE1234F"
    raw_aadhaar = "2345 6789 0123"
    raw_phone = "9819445566"
    ctx = _FakeToolContext(
        state={"verified_customer_id": 2, "verified_phone": "9819445566"}
    )

    booking = await book_rm_callback(
        customer_id=2,
        topic="Video KYC and Loan Inquiry",
        preferred_slot="Tomorrow 11:00 AM",
        notes=f"Customer PAN {raw_pan}, Aadhaar {raw_aadhaar}, call on {raw_phone}.",
        tool_context=ctx,
    )
    assert booking["status"] == "BOOKED"
    callback_id = booking["callback_id"]
    assert isinstance(callback_id, int)

    pool = db_connection._require_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT redacted_notes FROM callbacks WHERE callback_id = $1",
            callback_id,
        )
        assert row is not None
        stored_notes = row["redacted_notes"]
        assert raw_pan not in stored_notes
        assert raw_aadhaar not in stored_notes
        assert raw_phone not in stored_notes
        assert "[PAN_REDACTED]" in stored_notes
        assert "[AADHAAR_REDACTED]" in stored_notes
        assert "[PHONE_REDACTED]" in stored_notes

        # Clean up test row so seeded state stays tidy
        await conn.execute("DELETE FROM callbacks WHERE callback_id = $1", callback_id)
