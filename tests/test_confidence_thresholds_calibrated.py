"""Tests for the calibrated all-MiniLM-L12-v2 confidence thresholds.

The thresholds are calibrated against real cosine similarities produced by the
repo's retrieval pipeline (observed same-recipient matches sit in the
~0.40-0.65 band), so these tests pin behaviour at those observed values
rather than at generic sentence-embedding scores.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from backend.generation.confidence import (
    ConfidenceThresholds,
    assess_personalization_confidence,
)
from backend.generation.context_resolver import resolve_draft_context


def _iso_days_ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _make_example(
    *,
    audience_mode: str = "1on1_private",
    similarity: float = 0.55,
    days_ago: float = 6.0,
    account_id: str = "acct-a",
    idx: int = 1,
) -> dict:
    return {
        "message_id": f"msg-{audience_mode}-{idx}",
        "recipient_email": "alex@example.com",
        "recipient_domain": "example.com",
        "subject": "Quick sync",
        "clean_body": "Hi Alex, let us sync tomorrow.",
        "audience_mode": audience_mode,
        "similarity": similarity,
        "timestamp": _iso_days_ago(days_ago),
        "account_id": account_id,
    }


def test_calibrated_thresholds_use_observed_minilm_bands() -> None:
    """Thresholds must sit inside the real observed similarity band."""
    thresholds = ConfidenceThresholds()
    assert thresholds.min_usable_similarity == 0.40
    assert thresholds.high_min_similarity == 0.45
    assert thresholds.high_min_examples == 3
    assert thresholds.recent_window_days == 90.0


@pytest.mark.parametrize("similarity", [0.50, 0.55, 0.60, 0.65, 0.70])
def test_real_mid_band_matches_reach_high_confidence(similarity: float) -> None:
    """0.5-0.7 cosine matches are genuine same-recipient evidence -> "high"."""
    examples = [_make_example(similarity=similarity, days_ago=5.0, idx=i) for i in range(3)]
    conf = assess_personalization_confidence(examples, "1on1_private", account_id="acct-a")
    assert conf["level"] == "high", conf
    assert conf["fallback_applied"] is False
    assert conf["signals"]["usable_example_count"] == 3


def test_low_similarity_matches_are_rejected() -> None:
    """Below the usable floor there is no evidence -> "low"."""
    examples = [_make_example(similarity=0.25, days_ago=3.0, idx=i) for i in range(3)]
    conf = assess_personalization_confidence(examples, "1on1_private", account_id="acct-a")
    assert conf["level"] == "low"
    assert conf["fallback_applied"] is True
    assert conf["signals"]["usable_example_count"] == 0


def test_anti_compensation_gate_still_forces_low() -> None:
    """No audience-matched example can never be compensated by similarity."""
    examples = [
        _make_example(audience_mode="1on1_private", similarity=0.95, days_ago=2.0, idx=i)
        for i in range(5)
    ]
    conf = assess_personalization_confidence(examples, "group_cc", account_id="acct-a")
    assert conf["level"] == "low"
    assert conf["fallback_applied"] is True
    assert conf["signals"]["audience_matched_count"] == 0
    assert conf["signals"]["usable_example_count"] == 0


def test_stale_evidence_is_capped_at_medium() -> None:
    """Old-but-similar evidence is usable, never "high"."""
    examples = [_make_example(similarity=0.70, days_ago=200.0, idx=i) for i in range(4)]
    conf = assess_personalization_confidence(examples, "1on1_private", account_id="acct-a")
    assert conf["level"] == "medium"
    assert conf["fallback_applied"] is False
    assert conf["signals"]["newest_age_days"] >= 199.0


def test_limited_example_count_is_medium_not_high() -> None:
    """Two usable examples are not enough for "high"."""
    examples = [_make_example(similarity=0.62, days_ago=4.0, idx=i) for i in range(2)]
    conf = assess_personalization_confidence(examples, "1on1_private", account_id="acct-a")
    assert conf["level"] == "medium"
    assert conf["signals"]["usable_example_count"] == 2


def test_resolver_reports_high_for_calibrated_similarities() -> None:
    """The resolver must surface the calibrated level end to end."""
    examples = [_make_example(similarity=0.58, days_ago=5.0, idx=i) for i in range(4)]
    ctx = resolve_draft_context(
        to=["alex@example.com"],
        cc=[],
        bcc=[],
        account_id="acct-a",
        retrieved_emails=examples,
        recipient_profiles={},
        global_profile={
            "account_id": "acct-a",
            "deterministic_stylometry": {"exact_signoff": "Best regards"},
            "global_style_card": {"formality": "professional"},
            "global_learned_rules": [],
        },
    )
    assert ctx["resolution_meta"]["confidence"]["level"] == "high"
    assert ctx["cold_start_fallback"] is False


def test_cold_start_stays_low_with_calibrated_thresholds() -> None:
    """Cold-start recipients have no evidence and must stay "low"."""
    ctx = resolve_draft_context(
        to=["new.vendor@supplierco.com"],
        cc=[],
        bcc=[],
        account_id="acct-a",
        retrieved_emails=[],
        recipient_profiles={},
        global_profile={
            "account_id": "acct-a",
            "deterministic_stylometry": {"exact_signoff": "Best regards"},
            "global_style_card": {"formality": "professional"},
            "global_learned_rules": [],
        },
    )
    assert ctx["resolution_meta"]["confidence"]["level"] == "low"
    assert ctx["cold_start_fallback"] is True
