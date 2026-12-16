from __future__ import annotations

from compliance.pii_redactor import RedactionResult, redact_pii


def test_empty_and_clean_text() -> None:
    empty = redact_pii("")
    assert empty == RedactionResult(redacted_text="", detected_types=[])

    clean = redact_pii("Mujhe 500000 rupaye ka loan 36 months ke liye chahiye.")
    assert clean.redacted_text == "Mujhe 500000 rupaye ka loan 36 months ke liye chahiye."
    assert clean.detected_types == []


def test_pan_redaction_case_insensitive() -> None:
    res = redact_pii("Mera PAN number abcde1234f aur doosra XYZPQ9876K hai.")
    assert res.redacted_text == "Mera PAN number [PAN_REDACTED] aur doosra [PAN_REDACTED] hai."
    assert res.detected_types == ["PAN"]


def test_aadhaar_redaction_formats() -> None:
    spaced = redact_pii("Aadhaar: 2345 6789 0123")
    assert spaced.redacted_text == "Aadhaar: [AADHAAR_REDACTED]"
    assert spaced.detected_types == ["AADHAAR"]

    hyphenated = redact_pii("Aadhaar: 3456-7890-1234")
    assert hyphenated.redacted_text == "Aadhaar: [AADHAAR_REDACTED]"
    assert hyphenated.detected_types == ["AADHAAR"]

    compact = redact_pii("Aadhaar: 987654321098")
    assert compact.redacted_text == "Aadhaar: [AADHAAR_REDACTED]"
    assert compact.detected_types == ["AADHAAR"]


def test_indian_mobile_redaction_formats() -> None:
    plain = redact_pii("Call me on 9820112233 please.")
    assert plain.redacted_text == "Call me on [PHONE_REDACTED] please."
    assert plain.detected_types == ["PHONE"]

    hyphen_91 = redact_pii("Mobile +91-9819445566 and +91 6765001122")
    assert hyphen_91.redacted_text == "Mobile [PHONE_REDACTED] and [PHONE_REDACTED]"
    assert hyphen_91.detected_types == ["PHONE"]

    compact_91 = redact_pii("WhatsApp +919765001122")
    assert compact_91.redacted_text == "WhatsApp [PHONE_REDACTED]"
    assert compact_91.detected_types == ["PHONE"]


def test_bank_account_boundary_and_specificity() -> None:
    # 8 digits should not be masked; 9-18 digits should be masked as ACCOUNT
    res_8 = redact_pii("Ref code 12345678")
    assert res_8.detected_types == []

    res_9 = redact_pii("Acc 123456789")
    assert res_9.redacted_text == "Acc [ACCOUNT_REDACTED]"
    assert res_9.detected_types == ["ACCOUNT"]

    # 12 digits starting with 1 is NOT valid Aadhaar ([2-9] start), so falls through to ACCOUNT
    res_12_acct = redact_pii("Account 123456789012")
    assert res_12_acct.redacted_text == "Account [ACCOUNT_REDACTED]"
    assert res_12_acct.detected_types == ["ACCOUNT"]

    res_18 = redact_pii("Account 123456789012345678")
    assert res_18.redacted_text == "Account [ACCOUNT_REDACTED]"
    assert res_18.detected_types == ["ACCOUNT"]


def test_mixed_hinglish_specificity_order_and_idempotency() -> None:
    text = (
        "Account 112233445566, phone +91-9820112233, "
        "Aadhaar 2345-6789-0123, PAN ABCDE1234F, aur phone 9819445566."
    )
    first = redact_pii(text)
    assert first.redacted_text == (
        "Account [ACCOUNT_REDACTED], phone [PHONE_REDACTED], "
        "Aadhaar [AADHAAR_REDACTED], PAN [PAN_REDACTED], aur phone [PHONE_REDACTED]."
    )
    assert first.detected_types == ["PAN", "AADHAAR", "PHONE", "ACCOUNT"]

    second = redact_pii(first.redacted_text)
    assert second.redacted_text == first.redacted_text
    assert second.detected_types == []
