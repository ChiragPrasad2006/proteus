"""Tests for the sender/recipient role separation and low-confidence CC fallback.

These tests pin the behaviour introduced by:
- explicit AUTHOR / PRIMARY RECIPIENT / CC-BCC labelling in the drafter prompt
- the deterministic Sender-Salutation Guard in ``_post_process_draft``
- the concise low-confidence ``group_cc`` fallback directives
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from backend.generation.context_resolver import resolve_draft_context  # noqa: E402
from backend.generation.drafter import QwenDrafter  # noqa: E402
from backend.schemas import (  # noqa: E402
    CorpusStatistics,
    GlobalStyleCard,
    StylometryMetrics,
    UserStyleProfile,
)


def _profile() -> UserStyleProfile:
    return UserStyleProfile(
        profile_id="role-test",
        created_at="2026-01-01T00:00:00+00:00",
        deterministic_stylometry=StylometryMetrics(
            top_greetings=[{"pattern": "Hi {first_name},", "pct": 65.0}],
            exact_signoff="Best,\nAlex",
            avg_sentence_length_words=14.2,
            avg_email_length_words=68.0,
            avg_paragraph_count=2.8,
            exclamation_rate=0.02,
            emoji_rate=0.0,
            uses_bullet_lists_pct=0.18,
        ),
        global_style_card=GlobalStyleCard(
            formality="semi-formal",
            tone="clear, direct, technically precise",
            directness="balanced",
            vocabulary_level="advanced-technical",
            sentence_structure="short & punchy",
            formatting_preferences=["No markdown in emails"],
            characteristic_phrases=["Key constraint:"],
            source="heuristic",
            model="heuristic",
            sampled_email_count=0,
        ),
        corpus_statistics=CorpusStatistics(
            total_sent_emails=45, clean_emails_retained=45, top_recipients=[]
        ),
        global_learned_rules=["Sign off with exactly 'Best,\\nAlex'"],
    )


def _sender_profile() -> UserStyleProfile:
    profile = _profile()
    return profile


class PromptRoleSeparationTests(unittest.TestCase):
    """The prompt must name the author and the recipient unambiguously."""

    def setUp(self) -> None:
        self.drafter = QwenDrafter.__new__(QwenDrafter)
        self.profile = _profile()

    def _system_prompt(self, **kwargs) -> str:
        params = {
            "profile": self.profile,
            "examples": [],
            "to_recipients": ["sam.park@vertex.ai"],
            "cc_recipients": ["james.wilson@quantumventures.vc"],
            "bcc_recipients": [],
            "recipient_profiles": None,
            "first_name": "Sam",
            "context": None,
            "author_display_name": "Alex Chen",
        }
        params.update(kwargs)
        return self.drafter._build_system_prompt(**params)

    def test_prompt_labels_author_recipient_and_cc(self) -> None:
        prompt = self._system_prompt()
        self.assertIn("AUTHOR / SENDER (YOU): Alex Chen", prompt)
        self.assertIn("PRIMARY RECIPIENT (ADDRESS THIS PERSON): Sam (sam.park@vertex.ai)", prompt)
        self.assertIn("CC / BCC PARTICIPANTS", prompt)
        self.assertIn("james.wilson@quantumventures.vc", prompt)

    def test_prompt_warns_never_to_address_the_author(self) -> None:
        prompt = self._system_prompt()
        self.assertIn("NEVER address the email to this name", prompt)

    def test_prompt_without_cc_still_labels_author_and_recipient(self) -> None:
        prompt = self._system_prompt(cc_recipients=[])
        self.assertIn("AUTHOR / SENDER (YOU): Alex Chen", prompt)
        self.assertIn("PRIMARY RECIPIENT (ADDRESS THIS PERSON): Sam (sam.park@vertex.ai)", prompt)

    def test_prompt_never_addresses_sender_in_greeting_instruction(self) -> None:
        prompt = self._system_prompt()
        greeting_lines = [
            line for line in prompt.splitlines() if "GREETING TO USE" in line
        ]
        self.assertTrue(greeting_lines)
        for line in greeting_lines:
            self.assertNotIn("Alex", line)


class SenderSalutationGuardTests(unittest.TestCase):
    """``_post_process_draft`` must repair a salutation that addresses the author."""

    def setUp(self) -> None:
        self.drafter = QwenDrafter.__new__(QwenDrafter)
        self.profile = _profile()

    def test_sender_addressed_opening_is_replaced_with_recipient_greeting(self) -> None:
        draft = "Hi Alex,\n\nFriday deploy is on track.\n\nBest,\nAlex"
        result = self.drafter._post_process_draft(
            draft,
            self.profile,
            signoff="Best,\nAlex",
            greeting="Hey Sam,",
            sender_first_name="Alex",
            recipient_first_name="Sam",
        )
        self.assertTrue(result.startswith("Hey Sam,"), result)
        self.assertNotIn("Hi Alex", result)

    def test_recipient_addressed_opening_is_left_alone(self) -> None:
        draft = "Hi Sam,\n\nFriday deploy is on track.\n\nBest,\nAlex"
        result = self.drafter._post_process_draft(
            draft,
            self.profile,
            signoff="Best,\nAlex",
            greeting="Hey Sam,",
            sender_first_name="Alex",
            recipient_first_name="Sam",
        )
        self.assertTrue(result.startswith("Hi Sam,"), result)

    def test_guard_is_inert_when_sender_and_recipient_share_a_name(self) -> None:
        draft = "Hi Alex,\n\nBody.\n\nBest,\nAlex"
        result = self.drafter._post_process_draft(
            draft,
            self.profile,
            signoff="Best,\nAlex",
            greeting="Hi Alex,",
            sender_first_name="Alex",
            recipient_first_name="Alex",
        )
        self.assertTrue(result.startswith("Hi Alex,"), result)

    def test_missing_signoff_is_appended_exactly_once(self) -> None:
        draft = "Hi Sam,\n\nFriday deploy is on track."
        result = self.drafter._post_process_draft(
            draft,
            self.profile,
            signoff="Best,\nAlex",
            greeting="Hey Sam,",
            sender_first_name="Alex",
            recipient_first_name="Sam",
        )
        self.assertEqual(result.count("Best,\nAlex"), 1)
        self.assertTrue(result.endswith("Best,\nAlex"))

    def test_duplicate_signoff_is_collapsed_to_one(self) -> None:
        draft = "Hi Sam,\n\nBody.\n\nBest,\nAlex\n\nBest,\nAlex"
        result = self.drafter._post_process_draft(
            draft,
            self.profile,
            signoff="Best,\nAlex",
            greeting="Hey Sam,",
            sender_first_name="Alex",
            recipient_first_name="Sam",
        )
        self.assertEqual(result.count("Best,\nAlex"), 1)


class LowConfidenceGroupCcDirectiveTests(unittest.TestCase):
    """Low-confidence group CC must use a calm, minimal set of directives."""

    def _resolve(self, *, confidence: str):
        from backend.generation import context_resolver as resolver_module

        original = resolver_module.assess_personalization_confidence

        def fake(retrieved_emails, audience_type, account_id=None, thresholds=None, now_epoch=None):
            return {
                "level": confidence,
                "reason": "test",
                "fallback_applied": confidence == "low",
                "signals": {
                    "usable_example_count": 0 if confidence == "low" else 4,
                    "audience_matched_count": 0 if confidence == "low" else 4,
                    "audience_mismatched_count": 0,
                    "top_similarity": None if confidence == "low" else 0.62,
                    "avg_similarity": None if confidence == "low" else 0.55,
                    "newest_age_days": None if confidence == "low" else 6.0,
                    "median_age_days": None if confidence == "low" else 12.0,
                },
            }

        resolver_module.assess_personalization_confidence = fake
        # A high-confidence shared audience has matching group_cc examples.
        retrieved = (
            []
            if confidence == "low"
            else [
                {
                    "message_id": "g-1",
                    "recipient_email": "sam.park@vertex.ai",
                    "audience_mode": "group_cc",
                    "similarity": 0.62,
                    "timestamp": "2026-01-01T00:00:00+00:00",
                    "account_id": "account-A",
                }
            ]
        )
        try:
            return resolve_draft_context(
                to=["sam.park@vertex.ai"],
                cc=["james.wilson@quantumventures.vc"],
                bcc=[],
                account_id="account-A",
                retrieved_emails=retrieved,
                recipient_profiles={
                    "sam.park@vertex.ai": {
                        "account_id": "account-A",
                        "preferred_greeting": "Hey Sam,",
                        "learned_rules_json": [
                            "Casual tone okay - we've shipped 3 projects together",
                            "Can reference internal shorthand like 'the usual Friday deploy'",
                        ],
                    }
                },
                global_profile={
                    "account_id": "account-A",
                    "deterministic_stylometry": {
                        "exact_signoff": "Best,\nAlex",
                        "avg_sentence_length_words": 14.2,
                    },
                    "global_style_card": {"formality": "semi-formal", "tone": "clear"},
                    "global_learned_rules": ["No emojis, no exclamation marks"],
                },
            )
        finally:
            resolver_module.assess_personalization_confidence = original

    def test_low_confidence_group_cc_uses_concise_directives(self) -> None:
        result = self._resolve(confidence="low")
        directives = " ".join(result["policy_directives"]).lower()
        # The casual 1:1 rules are suppressed silently, not lectured to the model.
        self.assertNotIn("casual tone okay", directives)
        self.assertNotIn("usual friday deploy", directives)
        # A calm inclusive-context hint is present instead.
        self.assertTrue(
            any(
                "shared" in d.lower() or "everyone" in d.lower() or "inclusive" in d.lower()
                for d in result["policy_directives"]
            ),
            result["policy_directives"],
        )
        # Fewer, calmer constraints: no pile of per-rule prohibitions.
        self.assertLessEqual(len(result["policy_directives"]), 6, result["policy_directives"])

    def test_low_confidence_group_cc_keeps_explainability_accurate(self) -> None:
        result = self._resolve(confidence="low")
        explain = result["resolution_meta"]["explainability"]
        suppressed_text = " ".join(
            f"{item['rule']} {item['reason']}" for item in explain["suppressed_rules"]
        )
        self.assertIn("Casual tone okay", suppressed_text)
        # Private 1:1 shorthand must also be suppressed in a shared audience.
        self.assertIn("usual Friday deploy", suppressed_text)
        self.assertNotIn(
            "usual Friday deploy", " ".join(explain["recipient_rules_used"])
        )
        self.assertTrue(explain["default_style_used"])
        self.assertTrue(explain["default_style_reason"])
        self.assertEqual(explain["confidence_level"], "low")
        self.assertEqual(explain["audience_type"], "group_cc")

    def test_low_confidence_group_cc_keeps_concise_professional_greeting(self) -> None:
        result = self._resolve(confidence="low")
        self.assertEqual(result["greeting"], "Hi Sam,")
        self.assertEqual(result["signoff"], "Best,\nAlex")

    def test_high_confidence_group_cc_still_uses_examples(self) -> None:
        result = self._resolve(confidence="high")
        self.assertEqual(result["resolution_meta"]["explainability"]["confidence_level"], "high")
        # A high-confidence shared audience keeps its stricter directive set.
        joined = " ".join(result["policy_directives"])
        self.assertIn("Never use 'Hey' or 'Yo'", joined)


if __name__ == "__main__":
    unittest.main()
