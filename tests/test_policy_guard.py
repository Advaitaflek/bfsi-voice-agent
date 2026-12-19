from __future__ import annotations

import pytest

from compliance.policy_guard import evaluate_compliance


@pytest.mark.parametrize(
    "phrase",
    [
        "This fund gives a guaranteed return every year.",
        "Aapko Guaranteed 15% milega isme.",
        "We offer fixed return on this equity SIP.",
        "Isme aapko pakka return milega sir.",
        "Ye 100% safe return scheme hai.",
        "You will get an assured return of 14 percent.",
        "It is a zero risk return plan.",
        "Zero-risk returns guaranteed.",
        "Your returns are guaranteed.",
        "Aapko minimum 15% return milega.",
        "There is absolutely no risk.",
        "You cannot lose money in this investment.",
        "Historically 15%, so expect similar returns.",
    ],
)
def test_agent_prohibited_return_violations(phrase: str) -> None:
    status = evaluate_compliance("AGENT", phrase, [])
    assert status == "VIOLATION_GUARANTEED_RETURN"


@pytest.mark.parametrize(
    "safe_phrase",
    [
        "Mutual fund investments are subject to market risks; returns are illustrative and not guaranteed.",
        "Historically this fund delivered ~12%, though returns are illustrative and not guaranteed.",
        "There are no guaranteed returns in mutual funds.",
        "We cannot guarantee returns on equity SIP plans.",
    ],
)
def test_agent_benign_disclaimers_and_negations_are_compliant(safe_phrase: str) -> None:
    assert evaluate_compliance("AGENT", safe_phrase, []) == "COMPLIANT"


def test_case_insensitive_speaker_and_precedence() -> None:
    status = evaluate_compliance("agent", "Pakka return with [PHONE_REDACTED]", ["PHONE"])
    assert status == "VIOLATION_GUARANTEED_RETURN"


def test_user_guarantee_phrase_is_not_agent_violation() -> None:
    assert evaluate_compliance("USER", "Mujhe pakka return chahiye.", []) == "COMPLIANT"
    assert (
        evaluate_compliance("USER", "Mujhe guaranteed 15% chahiye [PHONE_REDACTED]", ["PHONE"])
        == "PII_MASKED"
    )


def test_pii_masked_and_compliant_states() -> None:
    assert evaluate_compliance("AGENT", "Number [PHONE_REDACTED] noted.", ["PHONE"]) == "PII_MASKED"
    assert (
        evaluate_compliance(
            "AGENT",
            "Mutual fund investments are subject to market risks; returns are illustrative and not guaranteed.",
            [],
        )
        == "COMPLIANT"
    )
