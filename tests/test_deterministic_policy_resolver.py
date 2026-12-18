"""Unit and integration tests for the deterministic personalization resolver.

Every test here is fully offline: the resolver itself is pure Python, and the
API tests mock the drafter and LanceDB retrieval. No Ollama server, no SMTP and
no real recipient addresses are involved.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from backend.config import Settings  # noqa: E402
from backend.generation.context_resolver import classify_audience, resolve_draft_context  # noqa: E402
from backend.generation.drafter import QwenDrafter  # noqa: E402
from backend.main import create_app  # noqa: E402
from backend.schemas import (  # noqa: E402
    CorpusStatistics,
    GlobalStyleCard,
    GreetingFrequency,
    RecipientProfile,
    StylometryMetrics,
    UserStyleProfile,
)
from backend.storage import ChatSessionStore, ProfileStore  # noqa: E402

CASUAL_RULE = "Use a casual Hey greeting and slang like bro with this recipient"


def _example(mode: str, message_id: str = "m-1") -> dict[str, Any]:
    return {
        "message_id": message_id,
        "recipient_email": "kamisama7892@gmail.com",
        "recipient_domain": "gmail.com",
        "subject": "Status update",
        "clean_body": "Hi,\n\nEverything is on track for Thursday.\n\nBest",
        "greeting": "Hi," if mode == "1on1_private" else "Hi everyone,",
        "signoff": "Best",
        "word_count": 120,
        "timestamp": "2026-01-01T00:00:00+00:00",
        "timestamp_epoch": 1767225600.0,
        "audience_mode": mode,
        "cc_count": 0 if mode == "1on1_private" else 2,
        "bcc_count": 0 if mode != "broadcast_bcc" else 3,
    }


def _global_profile(rules: list[str] | None = None) -> dict[str, Any]:
    return {
        "profile_id": "profile-under-test",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "deterministic_stylometry": {
            "top_greetings": [{"pattern": "Hello {first_name},", "pct": 100}],
            "exact_signoff": "Regards, Chirag",
            "avg_sentence_length_words": 16.0,
            "avg_email_length_words": 42.0,
            "avg_paragraph_count": 3.0,
            "exclamation_rate": 0.0,
            "emoji_rate": 0.0,
            "uses_bullet_lists_pct": 0.0,
        },
        "global_style_card": {
            "formality": "semi-formal",
            "tone": "blunt-technical",
            "directness": "balanced",
            "vocabulary_level": "standard-professional",
            "sentence_structure": "short & punchy",
            "formatting_preferences": [],
            "characteristic_phrases": [],
            "source": "heuristic",
            "model": "heuristic",
            "sampled_email_count": 0,
        },
        "corpus_statistics": {
            "total_sent_emails": 12,
            "clean_emails_retained": 8,
            "top_recipients": [],
        },
        "global_learned_rules": list(rules or []),
    }


def _recipient_profile() -> dict[str, Any]:
    return {
        "recipient_email": "kamisama7892@gmail.com",
        "recipient_domain": "gmail.com",
        "relationship_tier": "peer",
        "preferred_greeting": "Hey Jatin,",
        "sent_count": 7,
        "learned_rules_json": [CASUAL_RULE],
        "last_updated": datetime.now(timezone.utc).isoformat(),
    }


class ResolverUnitTests(unittest.TestCase):
    """Pure policy layer: no app, no database, no model."""

    def _resolve(self, *, to=None, cc=None, bcc=None, examples=None, instructions="", rules=None):
        return resolve_draft_context(
            to=to if to is not None else ["kamisama7892@gmail.com"],
            cc=cc or [],
            bcc=bcc or [],
            account_id="account-A",
            retrieved_emails=examples or [],
            recipient_profiles={"kamisama7892@gmail.com": _recipient_profile()},
            global_profile=_global_profile(rules),
            current_instructions=instructions,
        )

    def test_classify_audience_precedence(self) -> None:
        self.assertEqual(classify_audience(["a@example.com"], [], ["hidden@example.com"]), "broadcast_bcc")
        self.assertEqual(classify_audience(["a@example.com"], ["cc@example.com"], []), "group_cc")
        self.assertEqual(classify_audience(["a@example.com", "b@example.com"], [], []), "group_cc")
        self.assertEqual(classify_audience(["a@example.com"], [], []), "1on1_private")
        self.assertEqual(classify_audience([], [], ["hidden@example.com"]), "broadcast_bcc")

    def test_cc_added_suppresses_casual_greeting_and_rule(self) -> None:
        result = self._resolve(
            cc=["watcher@example.com"],
            examples=[_example("1on1_private"), _example("group_cc", "m-2")],
        )
        self.assertEqual(result["audience_type"], "group_cc")
        self.assertNotIn("Hey", result["greeting"])
        self.assertIn("Hi", result["greeting"])
        self.assertTrue(any(CASUAL_RULE in rule for rule in result["suppressed_rules"]))
        self.assertFalse(any(CASUAL_RULE in rule for rule in result["applied_rules"]))
        self.assertTrue(any("context sharing" in d.lower() or "self-contained" in d.lower()
                            for d in result["policy_directives"]))

    def test_cc_removed_restores_1on1_greeting_and_rule(self) -> None:
        result = self._resolve(examples=[_example("1on1_private")])
        self.assertEqual(result["audience_type"], "1on1_private")
        self.assertEqual(result["greeting"], "Hey Jatin,")
        self.assertTrue(any(CASUAL_RULE in rule for rule in result["applied_rules"]))
        self.assertEqual(result["suppressed_rules"], [])

    def test_bcc_switches_to_broadcast_and_suppresses_1on1(self) -> None:
        result = self._resolve(
            bcc=["hidden-1@example.com"],
            examples=[_example("broadcast_bcc")],
        )
        self.assertEqual(result["audience_type"], "broadcast_bcc")
        self.assertEqual(result["greeting"], "Hello everyone,")
        self.assertTrue(any(CASUAL_RULE in rule for rule in result["suppressed_rules"]))
        self.assertFalse(any(CASUAL_RULE in rule for rule in result["applied_rules"]))
        self.assertTrue(any("BCC" in d for d in result["policy_directives"]))

    def test_cold_start_group_fallback_excludes_1on1_examples(self) -> None:
        result = self._resolve(cc=["watcher@example.com"], examples=[_example("1on1_private")])
        self.assertTrue(result["cold_start_fallback"])
        self.assertEqual(result["examples"], [])
        probe = " ".join(result["policy_directives"] + result["applied_rules"]).lower()
        self.assertIn("evidence for this recipient/audience is low", probe)
        self.assertIn("professional baseline", probe)

    def test_group_examples_are_used_when_present(self) -> None:
        result = self._resolve(
            cc=["watcher@example.com"],
            examples=[_example("1on1_private"), _example("group_cc", "m-2")],
        )
        self.assertFalse(result["cold_start_fallback"])
        self.assertEqual([ex["message_id"] for ex in result["examples"]], ["m-2"])

    def test_tier1_formal_override_suppresses_casual_rules(self) -> None:
        result = self._resolve(
            instructions="/formal",
            rules=["Use casual slang and emojis in every email"],
            examples=[_example("1on1_private")],
        )
        self.assertEqual(result["audience_type"], "1on1_private")
        self.assertEqual(result["greeting"], "Hello Jatin,")
        self.assertTrue(any("casual" in rule.lower() for rule in result["suppressed_rules"]))

    def test_global_rules_apply_across_audiences(self) -> None:
        global_rule = "Always include a clear next step"
        private = self._resolve(rules=[global_rule])
        group = self._resolve(cc=["watcher@example.com"], rules=[global_rule])
        self.assertIn(f"Global rule: {global_rule}", private["applied_rules"])
        self.assertIn(f"Global rule: {global_rule}", group["applied_rules"])

    def test_account_isolation_never_leaks_other_account_rules(self) -> None:
        account_a = self._resolve(rules=["Account A only rule"])
        self.assertEqual(account_a["resolution_meta"]["account_id"], "account-A")
        self.assertIn("Account A only rule", " ".join(account_a["applied_rules"]))
        self.assertNotIn("Account B only rule", " ".join(account_a["applied_rules"]))

        # Records explicitly tagged for another account are ignored even if
        # a caller accidentally hands them to this resolution.
        foreign = resolve_draft_context(
            to=["kamisama7892@gmail.com"], cc=[], bcc=[], account_id="account-A",
            retrieved_emails=[{**_example("group_cc"), "account_id": "account-B"}],
            recipient_profiles={
                "kamisama7892@gmail.com": {**_recipient_profile(), "account_id": "account-B"}
            },
            global_profile={**_global_profile(["Account B only rule"]), "account_id": "account-B"},
        )
        self.assertNotIn("Account B only rule", " ".join(foreign["applied_rules"]))
        self.assertEqual(foreign["suppressed_rules"], [])
        # Neither B's greeting nor B's rules survive; a clean default is used.
        self.assertEqual(foreign["greeting"], "Hello,")

    def test_recipient_signoff_suppresses_conflicting_global_signoff_rule(self) -> None:
        global_signoff_rule = "Sign off with exactly 'Best,\\nAlex'"
        examples = [
            {
                **_example("1on1_private", f"m-{i}"),
                "recipient_email": "elena.rossi@designstudio.agency",
                "signoff": "Talk soon,\nAlex",
                "similarity": 0.75,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            for i in range(3)
        ]
        result = resolve_draft_context(
            to=["elena.rossi@designstudio.agency"],
            cc=[],
            bcc=[],
            account_id="account-A",
            retrieved_emails=examples,
            recipient_profiles={
                "elena.rossi@designstudio.agency": {
                    "account_id": "account-A",
                    "preferred_greeting": "Hey Elena,",
                    "learned_rules_json": [],
                }
            },
            global_profile={
                "account_id": "account-A",
                "deterministic_stylometry": {
                    "exact_signoff": "Best,\nAlex",
                    "avg_sentence_length_words": 14.2,
                },
                "global_learned_rules": [global_signoff_rule, "Lead with the ask"],
            },
        )
        self.assertEqual(result["signoff"], "Talk soon,\nAlex")
        self.assertIn(global_signoff_rule, result["suppressed_rules"])
        self.assertNotIn(f"Global rule: {global_signoff_rule}", result["applied_rules"])
        self.assertIn("Global rule: Lead with the ask", result["applied_rules"])
        self.assertTrue(
            any(
                item["rule"] == global_signoff_rule
                and item["reason"] == "Overridden by recipient-specific sign-off"
                for item in result["resolution_meta"]["explainability"]["suppressed_rules"]
            )
        )

    def test_recipient_signoff_override_disabled_on_group_cc_and_low_confidence(self) -> None:
        global_signoff_rule = "Sign off with exactly 'Best,\\nAlex'"
        profiles = {
            "elena.rossi@designstudio.agency": {
                "account_id": "account-A",
                "preferred_greeting": "Hey Elena,",
                "preferred_signoff": "Talk soon,\nAlex",
                "learned_rules_json": [],
            }
        }
        global_prof = {
            "account_id": "account-A",
            "deterministic_stylometry": {
                "exact_signoff": "Best,\nAlex",
                "avg_sentence_length_words": 14.2,
            },
            "global_learned_rules": [global_signoff_rule],
        }
        # Low-confidence 1:1 fallback suppresses recipient signoff -> keeps global rule
        low_res = resolve_draft_context(
            to=["elena.rossi@designstudio.agency"],
            cc=[],
            bcc=[],
            account_id="account-A",
            retrieved_emails=[],
            recipient_profiles=profiles,
            global_profile=global_prof,
        )
        self.assertEqual(low_res["signoff"], "Best,\nAlex")
        self.assertIn(f"Global rule: {global_signoff_rule}", low_res["applied_rules"])
        self.assertNotIn(global_signoff_rule, low_res["suppressed_rules"])

        # Group CC suppresses recipient signoff -> keeps global rule
        cc_res = resolve_draft_context(
            to=["elena.rossi@designstudio.agency"],
            cc=["watcher@example.com"],
            bcc=[],
            account_id="account-A",
            retrieved_emails=[],
            recipient_profiles=profiles,
            global_profile=global_prof,
        )
        self.assertEqual(cc_res["signoff"], "Best,\nAlex")
        self.assertIn(f"Global rule: {global_signoff_rule}", cc_res["applied_rules"])
        self.assertNotIn(global_signoff_rule, cc_res["suppressed_rules"])

    def test_negated_formality_rules_stay_active_in_group_and_broadcast(self) -> None:
        negated_global = "No emojis, no exclamation marks"
        negated_recipient = "Never use casual greetings - board members may be BCC'd"
        also_negated = "Avoid slang, informal phrasing, or banter without prior context"
        positive_mixed = "Use casual tone, no emojis"
        profiles = {
            "james.wilson@quantumventures.vc": {
                "account_id": "account-A",
                "preferred_greeting": "Hello James,",
                "learned_rules_json": [negated_recipient],
            }
        }
        global_prof = {
            "account_id": "account-A",
            "deterministic_stylometry": {"exact_signoff": "Best,\nAlex"},
            "global_learned_rules": [negated_global, also_negated, positive_mixed],
        }
        group_res = resolve_draft_context(
            to=["james.wilson@quantumventures.vc"],
            cc=["thomas.ng@regulatory.gov"],
            bcc=[],
            account_id="account-A",
            retrieved_emails=[],
            recipient_profiles=profiles,
            global_profile=global_prof,
        )
        self.assertIn(f"Global rule: {negated_global}", group_res["applied_rules"])
        self.assertIn(f"Global rule: {also_negated}", group_res["applied_rules"])
        self.assertIn(
            f"Recipient rule for james.wilson@quantumventures.vc: {negated_recipient}",
            group_res["applied_rules"],
        )
        self.assertNotIn(negated_global, group_res["suppressed_rules"])
        self.assertNotIn(negated_recipient, group_res["suppressed_rules"])
        self.assertIn(positive_mixed, group_res["suppressed_rules"])

        bcc_res = resolve_draft_context(
            to=["james.wilson@quantumventures.vc"],
            cc=[],
            bcc=["board@example.com"],
            account_id="account-A",
            retrieved_emails=[],
            recipient_profiles=profiles,
            global_profile=global_prof,
        )
        self.assertIn(f"Global rule: {negated_global}", bcc_res["applied_rules"])
        self.assertIn(f"Global rule: {also_negated}", bcc_res["applied_rules"])
        self.assertNotIn(negated_global, bcc_res["suppressed_rules"])
        self.assertNotIn(also_negated, bcc_res["suppressed_rules"])
        self.assertIn(positive_mixed, bcc_res["suppressed_rules"])


class _APITestBase(unittest.TestCase):
    """Temp-dir app/client fixtures with all model/embedder I/O mocked out."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.settings = Settings(
            local_user_data_dir=Path(self.temp_dir.name),
            profiler_mode="heuristic",
            model_name="not-installed-for-test",
        )
        # Never load sentence-transformers; retrieval is mocked in each test.
        self.load_patcher = patch("backend.main.LocalEmbedder.load", return_value=None)
        self.load_patcher.start()
        self.addCleanup(self.load_patcher.stop)

        self.app = create_app(settings=self.settings)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _create_account(self, email: str) -> str:
        return self.app.state.account_manager.create_account(email=email, display_name="Test User").account_id

    @staticmethod
    def _headers(account_id: str) -> dict[str, str]:
        return {"X-Account-ID": account_id}

    def _write_profile(self, account_id: str, rules: list[str] | None = None) -> ProfileStore:
        account_settings = self.settings.for_account(account_id)
        store = ProfileStore(account_settings)
        model = UserStyleProfile(
            profile_id="profile-under-test",
            created_at=datetime.now(timezone.utc),
            deterministic_stylometry=StylometryMetrics(
                top_greetings=[GreetingFrequency(pattern="Hello {first_name},", pct=100)],
                exact_signoff="Regards, Chirag",
                avg_sentence_length_words=16.0,
            ),
            global_style_card=GlobalStyleCard(
                formality="semi-formal", tone="blunt-technical", directness="balanced",
                vocabulary_level="standard-professional", sentence_structure="short & punchy",
                formatting_preferences=[], characteristic_phrases=[], source="heuristic",
                model="heuristic", sampled_email_count=0,
            ),
            corpus_statistics=CorpusStatistics(total_sent_emails=12, clean_emails_retained=8),
            global_learned_rules=list(rules or []),
        )
        store.save_profile(model)
        store.upsert_recipient_profile(RecipientProfile(
            recipient_email="kamisama7892@gmail.com",
            recipient_domain="gmail.com",
            preferred_greeting="Hey Jatin,",
            learned_rules_json=[CASUAL_RULE],
            sent_count=5,
        ))
        return store

    def _stage_draft(self, account_id: str, draft_id: str = "draft-under-test") -> str:
        account_settings = self.settings.for_account(account_id)
        store = self._write_profile(account_id)
        sessions = ChatSessionStore(account_settings.chat_sessions_path)
        session = sessions.create_session(account_id, title="Audience test")
        card = sessions.upsert_draft_card(
            session_id=session["session_id"],
            to=["kamisama7892@gmail.com"], cc=[], bcc=[],
            subject="Original subject", body="Original body",
            status="PENDING_REVIEW", draft_id=draft_id,
        )
        with sqlite3.connect(account_settings.sqlite_path) as connection:
            connection.execute(
                """INSERT INTO pending_drafts
                   (draft_id, profile_id, request_json, draft, created_at,
                    recipient_profiles_json, audience_type, resolution_meta_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    draft_id, "profile-under-test",
                    json.dumps({
                        "to": ["kamisama7892@gmail.com"], "cc": [], "bcc": [],
                        "subject": "Original subject", "session_id": session["session_id"],
                        "card_id": card["card_id"],
                    }),
                    "Original body", datetime.now(timezone.utc).isoformat(), "{}",
                    "1on1_private", "{}",
                ),
            )
        return session["session_id"]

    @staticmethod
    def _retrieval_mock(captured: dict[str, Any]):
        def fake_retrieve(_self, **kwargs):
            captured["retrieval"] = kwargs
            mode = kwargs.get("target_audience_mode", "1on1_private")
            captured.setdefault("retrieved_for", []).append(mode)
            return [_example(mode)]
        return fake_retrieve


class DraftPatchAudienceTests(_APITestBase):
    """PATCH /api/draft/{id} recomputes and persists audience on edits."""

    def test_adding_and_removing_cc_updates_stored_audience(self) -> None:
        account_id = self._create_account("patch@example.com")
        headers = self._headers(account_id)
        session_id = self._stage_draft(account_id)
        draft_id = "draft-under-test"

        added = self.client.patch(
            f"/api/draft/{draft_id}",
            json={"cc": ["watcher@example.com"]},
            headers=headers,
        )
        self.assertEqual(added.status_code, 200, added.text)
        self.assertEqual(added.json()["audience_type"], "group_cc")

        account_settings = self.settings.for_account(account_id)
        pending = ProfileStore(account_settings).load_pending_draft(draft_id)
        assert pending is not None
        self.assertEqual(pending["audience_type"], "group_cc")
        self.assertEqual(pending["request"]["cc"], ["watcher@example.com"])
        detail = self.client.get(f"/api/chat/sessions/{session_id}", headers=headers).json()
        self.assertEqual(detail["draft_cards"][0]["audience_type"], "group_cc")

        removed = self.client.patch(f"/api/draft/{draft_id}", json={"cc": []}, headers=headers)
        self.assertEqual(removed.json()["audience_type"], "1on1_private")
        pending = ProfileStore(account_settings).load_pending_draft(draft_id)
        assert pending is not None
        self.assertEqual(pending["audience_type"], "1on1_private")

    def test_bcc_edit_switches_to_broadcast(self) -> None:
        account_id = self._create_account("bcc@example.com")
        headers = self._headers(account_id)
        self._stage_draft(account_id)
        response = self.client.patch(
            "/api/draft/draft-under-test",
            json={"bcc": ["hidden@example.com"]},
            headers=headers,
        )
        self.assertEqual(response.json()["audience_type"], "broadcast_bcc")

    def test_patch_is_isolated_per_account(self) -> None:
        owner = self._create_account("owner@example.com")
        intruder = self._create_account("intruder@example.com")
        self._stage_draft(owner)
        response = self.client.patch(
            "/api/draft/draft-under-test", json={"cc": ["x@example.com"]},
            headers=self._headers(intruder),
        )
        self.assertEqual(response.status_code, 404)
        pending = ProfileStore(self.settings.for_account(owner)).load_pending_draft("draft-under-test")
        assert pending is not None
        self.assertEqual(pending["audience_type"], "1on1_private")


class TweakRecalculationTests(_APITestBase):
    """POST /api/draft/tweak re-resolves audience and re-filters retrieval."""

    def _tweak(self, headers: dict[str, str], *, cc: list[str], instruction: str = "make it shorter"):
        captured: dict[str, Any] = {}
        with patch(
            "backend.main.QwenDrafter.revise_email_draft", autospec=True,
            side_effect=lambda self, **kwargs: (
                captured.update({"drafter": kwargs}) or
                {"subject": "Revised", "body": "Revised body"}
            ),
        ), patch(
            "backend.main.LanceDBVectorStore.retrieve_few_shot_examples", autospec=True,
            side_effect=self._retrieval_mock(captured),
        ):
            response = self.client.post(
                "/api/draft/tweak",
                json={
                    "draft_id": "draft-under-test",
                    "tweak_instruction": instruction,
                    "current_to": ["kamisama7892@gmail.com"],
                    "current_cc": cc,
                    "current_bcc": [],
                    "current_subject": "Original subject",
                    "current_body": "Original body",
                },
                headers=headers,
            )
        return response, captured

    def test_adding_cc_shifts_tweak_to_group_and_persists(self) -> None:
        account_id = self._create_account("tweak@example.com")
        headers = self._headers(account_id)
        session_id = self._stage_draft(account_id)

        response, captured = self._tweak(headers, cc=["watcher@example.com"])
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["audience_type"], "group_cc")
        self.assertEqual(body["subject"], "Revised")
        self.assertEqual(body["resolution_meta"]["account_id"], account_id)

        context = captured["drafter"]["context"]
        self.assertEqual(context["audience_type"], "group_cc")
        self.assertEqual([ex["audience_mode"] for ex in context["examples"]], ["group_cc"])
        self.assertTrue(any(CASUAL_RULE in rule for rule in context["suppressed_rules"]))
        self.assertEqual(captured["retrieval"]["target_audience_mode"], "group_cc")
        self.assertTrue(captured["retrieval"]["strict_audience"])

        pending = ProfileStore(self.settings.for_account(account_id)).load_pending_draft("draft-under-test")
        assert pending is not None
        self.assertEqual(pending["audience_type"], "group_cc")
        self.assertEqual(pending["draft"], "Revised body")
        detail = ChatSessionStore(
            self.settings.for_account(account_id).chat_sessions_path
        ).get_session(session_id)
        assert detail is not None
        card = detail["draft_cards"][0]
        self.assertEqual(card["audience_type"], "group_cc")

        # Removing the Cc restores the recipient's 1:1 rules on the next tweak.
        removed, removed_captured = self._tweak(headers, cc=[])
        self.assertEqual(removed.json()["audience_type"], "1on1_private")
        restored = removed_captured["drafter"]["context"]
        self.assertTrue(any(CASUAL_RULE in rule for rule in restored["applied_rules"]))
        self.assertEqual([ex["audience_mode"] for ex in restored["examples"]], ["1on1_private"])

    def test_tweak_is_isolated_per_account(self) -> None:
        owner = self._create_account("tweak-owner@example.com")
        intruder = self._create_account("tweak-intruder@example.com")
        self._stage_draft(owner)
        response, _ = self._tweak(self._headers(intruder), cc=["watcher@example.com"])
        self.assertEqual(response.status_code, 404)
        pending = ProfileStore(self.settings.for_account(owner)).load_pending_draft("draft-under-test")
        assert pending is not None
        self.assertEqual(pending["audience_type"], "1on1_private")


class InitialGenerationTests(_APITestBase):
    """Initial generation routes through the resolver before prompting."""

    def test_generate_uses_resolved_group_context(self) -> None:
        account_id = self._create_account("generate@example.com")
        self._write_profile(account_id)
        captured: dict[str, Any] = {}
        with patch(
            "backend.main.QwenDrafter.generate_draft", autospec=True,
            side_effect=lambda self, **kwargs: (
                captured.update({"context": kwargs.get("context")}) or "Generated body"
            ),
        ), patch(
            "backend.main.LanceDBVectorStore.retrieve_few_shot_examples", autospec=True,
            side_effect=self._retrieval_mock(captured),
        ):
            response = self.client.post(
                "/api/draft/generate",
                json={
                    "intent_bullets": "- Share the rollout plan\n- Ask for feedback",
                    "recipient_email": "kamisama7892@gmail.com",
                    "cc": ["watcher@example.com"],
                },
                headers=self._headers(account_id),
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["audience_type"], "group_cc")
        self.assertEqual(captured["context"]["audience_type"], "group_cc")
        self.assertEqual([ex["audience_mode"] for ex in response.json()["retrieved_examples"]], ["group_cc"])


class PromptRoleSeparationTests(unittest.TestCase):
    """The drafter prompt must name the author and recipient unambiguously."""

    def setUp(self) -> None:
        self.drafter = QwenDrafter.__new__(QwenDrafter)
        self.profile = UserStyleProfile(
            profile_id="role-test",
            created_at=datetime.now(timezone.utc),
            deterministic_stylometry=StylometryMetrics(
                top_greetings=[{"pattern": "Hi {first_name},", "pct": 65.0}],
                exact_signoff="Best,\nAlex",
                avg_sentence_length_words=14.2,
                avg_email_length_words=68.0,
                avg_paragraph_count=2.8,
            ),
            global_style_card=GlobalStyleCard(
                formality="semi-formal",
                tone="clear",
                directness="balanced",
                vocabulary_level="advanced-technical",
                sentence_structure="short & punchy",
                formatting_preferences=[],
                characteristic_phrases=[],
                source="heuristic",
                model="heuristic",
                sampled_email_count=0,
            ),
            corpus_statistics=CorpusStatistics(
                total_sent_emails=45, clean_emails_retained=45, top_recipients=[]
            ),
            global_learned_rules=[],
        )

    def _prompt(self, **kwargs) -> str:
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

    def test_prompt_separates_author_from_recipient(self) -> None:
        prompt = self._prompt()
        self.assertIn("AUTHOR / SENDER (YOU): Alex Chen", prompt)
        self.assertIn(
            "PRIMARY RECIPIENT (ADDRESS THIS PERSON): Sam (sam.park@vertex.ai)", prompt
        )
        self.assertIn("CC / BCC PARTICIPANTS", prompt)
        self.assertIn("james.wilson@quantumventures.vc", prompt)

    def test_prompt_forbids_addressing_the_author(self) -> None:
        self.assertIn("NEVER address the email to this name", self._prompt())

    def test_greeting_instruction_never_names_the_author(self) -> None:
        prompt = self._prompt()
        greeting_lines = [line for line in prompt.splitlines() if "GREETING TO USE" in line]
        self.assertTrue(greeting_lines)
        for line in greeting_lines:
            self.assertNotIn("Alex", line)


class SenderSalutationGuardTests(unittest.TestCase):
    """``_post_process_draft`` must repair a salutation that addresses the author."""

    def setUp(self) -> None:
        self.drafter = QwenDrafter.__new__(QwenDrafter)
        self.profile = UserStyleProfile(
            profile_id="guard-test",
            created_at=datetime.now(timezone.utc),
            deterministic_stylometry=StylometryMetrics(
                top_greetings=[{"pattern": "Hi {first_name},", "pct": 65.0}],
                exact_signoff="Best,\nAlex",
                avg_sentence_length_words=14.2,
                avg_email_length_words=68.0,
                avg_paragraph_count=2.8,
            ),
            global_style_card=GlobalStyleCard(
                formality="semi-formal",
                tone="clear",
                directness="balanced",
                vocabulary_level="advanced-technical",
                sentence_structure="short & punchy",
                formatting_preferences=[],
                characteristic_phrases=[],
                source="heuristic",
                model="heuristic",
                sampled_email_count=0,
            ),
            corpus_statistics=CorpusStatistics(
                total_sent_emails=45, clean_emails_retained=45, top_recipients=[]
            ),
            global_learned_rules=[],
        )

    def _process(self, draft: str, **kwargs) -> str:
        params = {
            "signoff": "Best,\nAlex",
            "greeting": "Hey Sam,",
            "sender_first_name": "Alex",
            "recipient_first_name": "Sam",
        }
        params.update(kwargs)
        return self.drafter._post_process_draft(draft, self.profile, **params)

    def test_sender_addressed_opening_becomes_recipient_greeting(self) -> None:
        result = self._process("Hi Alex,\n\nFriday deploy is on track.")
        self.assertTrue(result.startswith("Hey Sam,"), result)
        self.assertNotIn("Hi Alex", result)

    def test_recipient_addressed_opening_is_untouched(self) -> None:
        result = self._process("Hi Sam,\n\nFriday deploy is on track.")
        self.assertTrue(result.startswith("Hi Sam,"), result)

    def test_guard_is_inert_when_both_names_match(self) -> None:
        result = self._process(
            "Hi Alex,\n\nBody.",
            greeting="Hi Alex,",
            recipient_first_name="Alex",
        )
        self.assertTrue(result.startswith("Hi Alex,"), result)

    def test_signoff_present_exactly_once(self) -> None:
        result = self._process("Hi Sam,\n\nBody.")
        self.assertEqual(result.count("Best,\nAlex"), 1)
        self.assertTrue(result.endswith("Best,\nAlex"))

    def test_duplicate_signoff_is_collapsed(self) -> None:
        result = self._process("Hi Sam,\n\nBody.\n\nBest,\nAlex\n\nBest,\nAlex")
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

    def test_low_confidence_group_cc_directives_are_concise(self) -> None:
        result = self._resolve(confidence="low")
        directives = " ".join(result["policy_directives"]).lower()
        # Suppressed rules are recorded, not narrated back to the model.
        self.assertNotIn("casual tone okay", directives)
        self.assertNotIn("usual friday deploy", directives)
        # A calm inclusive hint replaces the prohibition stack.
        self.assertTrue(
            any(
                "shared" in d.lower() or "everyone" in d.lower() or "inclusive" in d.lower()
                for d in result["policy_directives"]
            ),
            result["policy_directives"],
        )
        self.assertLessEqual(len(result["policy_directives"]), 6, result["policy_directives"])

    def test_low_confidence_group_cc_explainability_stays_accurate(self) -> None:
        result = self._resolve(confidence="low")
        explain = result["resolution_meta"]["explainability"]
        suppressed_text = " ".join(
            f"{item['rule']} {item['reason']}" for item in explain["suppressed_rules"]
        )
        self.assertIn("Casual tone okay", suppressed_text)
        self.assertIn("usual Friday deploy", suppressed_text)
        self.assertNotIn("usual Friday deploy", " ".join(explain["recipient_rules_used"]))
        self.assertTrue(explain["default_style_used"])
        self.assertTrue(explain["default_style_reason"])
        self.assertEqual(explain["confidence_level"], "low")
        self.assertEqual(explain["audience_type"], "group_cc")

    def test_low_confidence_group_cc_keeps_concise_greeting(self) -> None:
        result = self._resolve(confidence="low")
        self.assertEqual(result["greeting"], "Hi Sam,")
        self.assertEqual(result["signoff"], "Best,\nAlex")

    def test_high_confidence_group_cc_keeps_strict_directives(self) -> None:
        result = self._resolve(confidence="high")
        self.assertEqual(
            result["resolution_meta"]["explainability"]["confidence_level"], "high"
        )
        self.assertIn("Never use 'Hey' or 'Yo'", " ".join(result["policy_directives"]))

    def test_low_confidence_fallback_includes_factual_grounding_in_prompt(self) -> None:
        result = self._resolve(confidence="low")
        directives_text = " ".join(result["policy_directives"]).lower()
        self.assertIn("tier 1 factual grounding", directives_text)
        self.assertIn("key=value", directives_text)
        self.assertIn("never invent timelines", directives_text)

        drafter = QwenDrafter.__new__(QwenDrafter)
        profile = UserStyleProfile(
            profile_id="p-grounding",
            created_at=datetime.now(timezone.utc),
            deterministic_stylometry=StylometryMetrics(exact_signoff="Best,\nAlex"),
            global_style_card=GlobalStyleCard(
                formality="semi-formal",
                tone="clear",
                directness="balanced",
                vocabulary_level="standard-professional",
                sentence_structure="short & punchy",
                formatting_preferences=[],
                characteristic_phrases=["Ship date doesn't move"],
                source="heuristic",
                model="heuristic",
                sampled_email_count=0,
            ),
            corpus_statistics=CorpusStatistics(total_sent_emails=0, clean_emails_retained=0),
            global_learned_rules=["No emojis, no exclamation marks"],
        )
        system_prompt = drafter._build_system_prompt(
            profile=profile,
            examples=[],
            to_recipients=["sam.park@vertex.ai"],
            cc_recipients=["james.wilson@quantumventures.vc"],
            bcc_recipients=[],
            first_name="Sam",
            context=result,
            author_display_name="Alex Chen",
        )
        lower_prompt = system_prompt.lower()
        self.assertIn("tier 1 factual grounding", lower_prompt)
        self.assertIn("key=value", lower_prompt)
        self.assertIn("never invent timelines", lower_prompt)
        self.assertIn("never let characteristic style phrases displace requested facts", lower_prompt)
        self.assertIn("do not drop requested facts", lower_prompt)


if __name__ == "__main__":
    unittest.main()
