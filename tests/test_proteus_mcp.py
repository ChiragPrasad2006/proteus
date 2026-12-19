"""Offline privacy & contract tests for the Phase 1 Privacy-Enclave MCP bridge.

Zero real IMAP/SMTP/Gmail/Ollama calls: connectors, the local model, and the
MCP bridge's HTTP client are all mocked, and every SQLite/LanceDB path lives
in a temporary directory.

The suite proves three things:

1. **Contract** — all four ``/api/mcp/*`` routes work end to end and return
   the documented sanitized schema.
2. **Zero leakage** — a private inbox message, a sent email, and a learned
   rule are seeded with distinctive tokens; none of them ever appear in an
   MCP response (success *or* error paths).
3. **Isolation & hygiene** — ``X-Account-ID`` scopes every route, one account
   cannot touch another account's drafts, and the ``mcp_server`` package never
   imports ``backend``/``lancedb``/``sqlite3``/``sentence_transformers``.
"""

from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.automation import Contact, ContactResolver
from backend.config import Settings
from backend.main import create_app
from backend.schemas import (
    ApproveAndLearnResponse,
    CleanedSentEmail,
    CorpusStatistics,
    GlobalStyleCard,
    GreetingFrequency,
    RecipientProfile,
    SendReceipt,
    StylometryMetrics,
    UserStyleProfile,
)
from backend.storage import ChatSessionStore, ProfileStore

# --- distinctive tokens that must never cross the enclave boundary ---------
SECRET_INBOX_TOKEN = "SECRET_INBOX_TOKEN_999"
SECRET_SENT_HISTORY = "SECRET_SENT_HISTORY_888"
SECRET_RULE_TEXT = "SECRET_RULE_TEXT_777"

ALL_SECRETS = (SECRET_INBOX_TOKEN, SECRET_SENT_HISTORY, SECRET_RULE_TEXT)

#: The private inbox message body and its subject line.
PRIVATE_SUBJECT = "Board strategy confidential"
PRIVATE_BODY = f"Only for the board. {SECRET_INBOX_TOKEN} do not forward."

#: The historical sent email body.
SENT_BODY = f"Following up on last quarter. {SECRET_SENT_HISTORY}"

#: The learned style rule text.
LEARNED_RULE = f"Always sign off with a warm thank you. {SECRET_RULE_TEXT}"


def _profile(profile_id: str = "profile-mcp") -> UserStyleProfile:
    """Build a minimal but valid style profile for the fixture."""
    return UserStyleProfile(
        profile_id=profile_id,
        created_at=datetime.now(timezone.utc),
        deterministic_stylometry=StylometryMetrics(
            top_greetings=[GreetingFrequency(pattern="Hi {first_name},", pct=100.0)],
            exact_signoff="Best,\nAlex",
            avg_sentence_length_words=14.0,
        ),
        global_style_card=GlobalStyleCard(
            formality="semi-formal",
            tone="clear and direct",
            directness="balanced",
            vocabulary_level="standard-professional",
            sentence_structure="short & punchy",
            formatting_preferences=[],
            characteristic_phrases=[],
            source="heuristic",
            model="heuristic",
            sampled_email_count=4,
        ),
        corpus_statistics=CorpusStatistics(
            total_sent_emails=4, clean_emails_retained=4, top_recipients=[]
        ),
        global_learned_rules=[LEARNED_RULE],
    )


class _FakeInboxConnector:
    """Read-only inbox connector double; never touches a real mailbox."""

    def __init__(self, threads: list[dict[str, Any]], details: dict[str, Any]) -> None:
        self._threads = threads
        self._details = details

    def fetch_inbox_threads(self, limit: int = 25) -> list[dict[str, Any]]:
        return list(self._threads[:limit])

    def fetch_thread_messages(
        self, thread_id: str, limit: int = 100
    ) -> dict[str, Any] | None:
        return self._details.get(thread_id)


class _McpTestBase(unittest.TestCase):
    """Temp-dir app/client fixture with all model, embedder, and HTTP I/O mocked."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.settings = Settings(
            local_user_data_dir=Path(self.temp_dir.name),
            profiler_mode="heuristic",
            model_name="not-installed-for-test",
        )
        # Never load sentence-transformers; retrieval is mocked per test.
        self.load_patcher = patch("backend.main.LocalEmbedder.load", return_value=None)
        self.load_patcher.start()
        self.addCleanup(self.load_patcher.stop)

        self.app = create_app(settings=self.settings)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    # --- fixtures -----------------------------------------------------------
    def _create_account(self, email: str, display_name: str = "Test User") -> str:
        account = self.app.state.account_manager.create_account(
            email=email, display_name=display_name
        )
        return account.account_id

    @staticmethod
    def _headers(account_id: str) -> dict[str, str]:
        return {"X-Account-ID": account_id}

    def _seed_profile(self, account_id: str) -> ProfileStore:
        """Write the profile, a learned rule, and a sent-history corpus."""
        store = ProfileStore(self.settings.for_account(account_id))
        store.save_profile(_profile())
        store.upsert_recipient_profile(
            RecipientProfile(
                recipient_email="sam.park@vertex.ai",
                recipient_domain="vertex.ai",
                relationship_tier="peer",
                preferred_greeting="Hey Sam,",
                sent_count=7,
                learned_rules_json=[LEARNED_RULE],
            )
        )
        store.save_cleaned_emails(
            [
                CleanedSentEmail(
                    message_id="sent-1",
                    recipient_email="sam.park@vertex.ai",
                    recipient_domain="vertex.ai",
                    subject="Roadmap sync",
                    raw_body=SENT_BODY,
                    clean_body=SENT_BODY,
                    signature="",
                    word_count=len(SENT_BODY.split()),
                    timestamp=datetime.now(timezone.utc),
                    thread_id="sent-thread-1",
                )
            ]
        )
        return store

    def _seed_contacts(self, account_id: str) -> None:
        resolver = ContactResolver(self.settings.for_account(account_id).contacts_path)
        resolver.upsert_contact(
            Contact(
                email="sam.park@vertex.ai",
                full_name="Sam Park",
                first_name="Sam",
                last_name="Park",
                company_domain="vertex.ai",
            )
        )

    def _seed_inbox(
        self, account_id: str, *, ambiguous: bool = False
    ) -> _FakeInboxConnector:
        """Seed a private inbox thread (and optionally a second tied thread)."""
        private_thread = {
            "thread_id": "thread-private-1",
            "subject": PRIVATE_SUBJECT,
            "snippet": PRIVATE_BODY[:80],
            "last_message_at": "2026-12-17T10:00:00+00:00",
            "message_count": 1,
            "participants": ["sam.park@vertex.ai"],
            "unread": False,
            "latest_sender_name": "Sam Park",
            "latest_sender_email": "sam.park@vertex.ai",
        }
        details = {
            "thread-private-1": {
                "thread_id": "thread-private-1",
                "subject": PRIVATE_SUBJECT,
                "participants": ["sam.park@vertex.ai"],
                "messages": [
                    {
                        "message_id": "<private-1@vertex.ai>",
                        "from_name": "Sam Park",
                        "from_email": "sam.park@vertex.ai",
                        "to": ["alex@nexus.ai"],
                        "cc": [],
                        "date": "Thu, 17 Dec 2026 10:00:00 +0000",
                        "subject": PRIVATE_SUBJECT,
                        "body_text": PRIVATE_BODY,
                        "in_reply_to": "",
                        "references": [],
                    }
                ],
            }
        }
        threads = [private_thread]

        if ambiguous:
            # A second thread with identical sender/subject keywords makes the
            # top two scores tie, which must surface as AMBIGUOUS_THREAD.
            tied_thread = dict(private_thread)
            tied_thread["thread_id"] = "thread-private-2"
            threads.append(tied_thread)
            details["thread-private-2"] = {
                **details["thread-private-1"],
                "thread_id": "thread-private-2",
            }

        store = ProfileStore(self.settings.for_account(account_id))
        store.save_inbox_threads_cache(threads)
        return _FakeInboxConnector(threads, details)

    # --- mocked model --------------------------------------------------------
    def _draft_patch(self, body: str = "Hi Sam,\n\nDraft body.\n\nBest,\nAlex") -> Any:
        return patch(
            "backend.main.QwenDrafter.generate_draft",
            autospec=True,
            side_effect=lambda self, **kwargs: body,
        )

    def _revise_patch(self, body: str = "Hi Sam,\n\nRevised body.\n\nBest,\nAlex") -> Any:
        return patch(
            "backend.main.QwenDrafter.revise_email_draft",
            autospec=True,
            side_effect=lambda self, **kwargs: {"subject": "Revised", "body": body},
        )

    def _retrieval_patch(self) -> Any:
        """Return no examples: retrieval must not need a model or vector store."""
        return patch(
            "backend.main.LanceDBVectorStore.retrieve_few_shot_examples",
            autospec=True,
            return_value=[],
        )


class _LeakAssertions(unittest.TestCase):
    """Mixin asserting that no seeded secret ever appears in a response."""

    def assert_no_leak(self, response: Any, label: str) -> None:
        text = response.text
        for secret in ALL_SECRETS:
            self.assertNotIn(
                secret,
                text,
                f"{label} leaked {secret!r}: {text[:500]}",
            )


class McpDraftEmailTests(_McpTestBase, _LeakAssertions):
    """POST /api/mcp/draft-email stages a sanitized draft."""

    def test_draft_email_returns_sanitized_schema(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        self._seed_contacts(account_id)

        with self._draft_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={
                    "to": ["sam.park@vertex.ai"],
                    "instruction": "Share the updated launch timeline.",
                    "subject_hint": "Launch timeline",
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "draft-email")
        body = response.json()
        self.assertEqual(
            set(body),
            {
                "draft_id",
                "status",
                "to",
                "cc",
                "bcc",
                "subject",
                "body",
                "explainability",
                "workspace_url",
                "redacted",
                "privacy_mode",
            },
        )
        self.assertEqual(body["status"], "PENDING_REVIEW")
        self.assertFalse(body["redacted"])
        self.assertEqual(body["privacy_mode"], "standard")
        self.assertEqual(body["to"], ["sam.park@vertex.ai"])
        self.assertEqual(body["subject"], "Launch timeline")
        self.assertTrue(body["draft_id"])
        self.assertEqual(
            body["workspace_url"],
            f"http://127.0.0.1:8000/workspace?draft_id={body['draft_id']}",
        )

    def test_explainability_contains_only_counts_and_enums(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        self._seed_contacts(account_id)

        with self._draft_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={"to": ["sam.park@vertex.ai"], "instruction": "Say hello."},
            )

        self.assertEqual(response.status_code, 200, response.text)
        explainability = response.json()["explainability"]
        self.assertEqual(
            set(explainability),
            {
                "audience_type",
                "confidence_level",
                "retrieved_examples_count",
                "recipient_rules_applied_count",
                "suppressed_rules_count",
                "default_style_used",
            },
        )
        self.assertIn(explainability["audience_type"], ("1on1_private", "group_cc", "broadcast_bcc"))
        self.assertIn(explainability["confidence_level"], ("high", "medium", "low"))
        for key in (
            "retrieved_examples_count",
            "recipient_rules_applied_count",
            "suppressed_rules_count",
        ):
            self.assertIsInstance(explainability[key], int)
            self.assertGreaterEqual(explainability[key], 0)
        self.assertIsInstance(explainability["default_style_used"], bool)

    def test_draft_is_staged_as_pending_review_and_never_sent(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        self._seed_contacts(account_id)

        with self._draft_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={"to": ["sam.park@vertex.ai"], "instruction": "Say hello."},
            )

        self.assertEqual(response.status_code, 200, response.text)
        draft_id = response.json()["draft_id"]
        pending = ProfileStore(self.settings.for_account(account_id)).load_pending_draft(
            draft_id
        )
        self.assertIsNotNone(pending)
        assert pending is not None
        self.assertEqual(pending["audience_type"], "1on1_private")

    def test_ambiguous_recipient_returns_409_without_contact_list(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        resolver = ContactResolver(self.settings.for_account(account_id).contacts_path)
        for first, last, email in (
            ("Sam", "Park", "sam.park@vertex.ai"),
            ("Sam", "Patel", "sam.patel@vertex.ai"),
        ):
            resolver.upsert_contact(
                Contact(
                    email=email,
                    full_name=f"{first} {last}",
                    first_name=first,
                    last_name=last,
                    company_domain="vertex.ai",
                )
            )

        with self._draft_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={"to": ["Sam"], "instruction": "Say hello."},
            )

        self.assertEqual(response.status_code, 409, response.text)
        self.assert_no_leak(response, "ambiguous recipient")
        body = response.json()
        self.assertEqual(body["error"], "AMBIGUOUS_RECIPIENT")
        self.assertEqual(
            body["message"], "Multiple local contacts match; provide an email address."
        )
        # The candidate list must never be dumped to the caller.
        self.assertNotIn("candidates", body)
        self.assertNotIn("sam.patel@vertex.ai", response.text)

    def test_unknown_recipient_name_returns_404(self) -> None:
        """A name matching no local contact is rejected without leaking the registry."""
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        self._seed_contacts(account_id)

        with self._draft_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={"to": ["Nobody Familiar"], "instruction": "Say hello."},
            )

        self.assertEqual(response.status_code, 404, response.text)
        self.assert_no_leak(response, "unknown recipient")
        self.assertEqual(response.json()["error"], "UNKNOWN_RECIPIENT")
        # The known contact must not be disclosed alongside the failure.
        self.assertNotIn("sam.park@vertex.ai", response.text)

    def test_literal_address_not_in_the_registry_is_still_draftable(self) -> None:
        """An explicit address is accepted: drafts are staged, never sent."""
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        self._seed_contacts(account_id)

        with self._draft_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={"to": ["new.person@example.com"], "instruction": "Say hello."},
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "new address")
        self.assertEqual(response.json()["to"], ["new.person@example.com"])
        self.assertEqual(response.json()["status"], "PENDING_REVIEW")

    def test_draft_email_bcc_sets_broadcast_bcc(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        self._seed_contacts(account_id)

        with self._draft_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={
                    "to": ["sam.park@vertex.ai"],
                    "bcc": ["list-a@example.com", "list-b@example.com"],
                    "instruction": "Share the quarterly note.",
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "draft-email bcc")
        self.assertEqual(response.json()["explainability"]["audience_type"], "broadcast_bcc")

    def test_draft_email_falls_back_cleanly_when_model_unavailable(self) -> None:
        from backend.generation import DrafterUnavailable

        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        self._seed_contacts(account_id)

        with patch(
            "backend.main.QwenDrafter.generate_draft",
            autospec=True,
            side_effect=DrafterUnavailable("offline"),
        ), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={"to": ["sam.park@vertex.ai"], "instruction": "Quick ping."},
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "draft-email fallback")
        body = response.json()
        self.assertEqual(body["status"], "PENDING_REVIEW")
        self.assertIn("Quick ping.", body["body"])

    def test_real_resolution_meta_with_seeded_rule_and_example_leaks_no_secrets(self) -> None:
        """Real resolve_draft_context output containing rule/example secrets is sanitized."""
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        self._seed_contacts(account_id)
        retrieved = [
            {
                "message_id": "sent-1",
                "recipient_email": "sam.park@vertex.ai",
                "recipient_domain": "vertex.ai",
                "subject": "Roadmap sync",
                "clean_body": SENT_BODY,
                "body": SENT_BODY,
                "audience_type": "1on1_private",
                "distance": 0.12,
                "score": 0.88,
            }
        ]

        with self._draft_patch("Clean draft."), patch(
            "backend.main.LanceDBVectorStore.retrieve_few_shot_examples",
            autospec=True,
            return_value=retrieved,
        ):
            response = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={"to": ["sam.park@vertex.ai"], "instruction": "Follow up on roadmap."},
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "real resolution_meta")
        explain = response.json()["explainability"]
        self.assertGreaterEqual(explain["retrieved_examples_count"], 1)
        self.assertGreaterEqual(explain["recipient_rules_applied_count"], 1)


class McpDraftReplyTests(_McpTestBase, _LeakAssertions):
    """POST /api/mcp/draft-reply matches threads locally and never leaks them."""

    def _reply(self, account_id: str, **payload: Any) -> Any:
        with self._draft_patch(), self._retrieval_patch():
            return self.client.post(
                "/api/mcp/draft-reply",
                headers=self._headers(account_id),
                json=payload,
            )

    def test_draft_reply_returns_sanitized_schema(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        connector = self._seed_inbox(account_id)

        with patch(
            "backend.main.get_connector_for_account", return_value=connector
        ):
            response = self._reply(
                account_id,
                thread_query="sam.park board strategy",
                instruction="Confirm the timeline.",
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "draft-reply")
        body = response.json()
        self.assertEqual(body["status"], "PENDING_REVIEW")
        self.assertEqual(body["to"], ["sam.park@vertex.ai"])
        self.assertTrue(body["subject"].startswith("Re:"))
        self.assertFalse(body["redacted"])
        self.assertEqual(body["privacy_mode"], "standard")
        self.assertEqual(
            set(body),
            {
                "draft_id",
                "status",
                "to",
                "cc",
                "bcc",
                "subject",
                "body",
                "explainability",
                "workspace_url",
                "redacted",
                "privacy_mode",
            },
        )

    def test_draft_reply_stages_in_reply_to_and_references(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        connector = self._seed_inbox(account_id)

        with patch(
            "backend.main.get_connector_for_account", return_value=connector
        ):
            response = self._reply(
                account_id,
                thread_query="sam.park board strategy",
                instruction="Confirm the timeline.",
            )

        self.assertEqual(response.status_code, 200, response.text)
        pending = ProfileStore(self.settings.for_account(account_id)).load_pending_draft(
            response.json()["draft_id"]
        )
        self.assertIsNotNone(pending)
        assert pending is not None
        self.assertEqual(pending["request"]["in_reply_to"], "<private-1@vertex.ai>")
        self.assertEqual(pending["request"]["references"], ["<private-1@vertex.ai>"])

    def test_router_injects_no_thread_data_outside_the_model_body(self) -> None:
        """Only the model's own body may echo thread text.

        The router's contribution to the response is the envelope, the
        sanitized badge, and the workspace link.  No thread snippet, body, or
        sender list is added by the router itself.
        """
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        connector = self._seed_inbox(account_id)
        marker = "DRAFT-MARKER"

        with patch(
            "backend.main.get_connector_for_account", return_value=connector
        ), patch(
            "backend.main.QwenDrafter.generate_draft",
            autospec=True,
            side_effect=lambda self, **kwargs: marker,
        ), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/draft-reply",
                headers=self._headers(account_id),
                json={
                    "thread_query": "sam.park board strategy",
                    "instruction": "Confirm the timeline.",
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "reply envelope")
        body = response.json()
        # The body is exactly what the drafter produced — nothing added.
        self.assertEqual(body["body"], marker)
        # The snippet never appears, even though the cached thread carried one.
        self.assertNotIn(PRIVATE_BODY[:80], response.text)

    def test_router_injects_no_corpus_text_outside_the_model_body(self) -> None:
        """The sent corpus is an internal prompt input only."""
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        self._seed_contacts(account_id)
        marker = "DRAFT-MARKER"

        with patch(
            "backend.main.QwenDrafter.generate_draft",
            autospec=True,
            side_effect=lambda self, **kwargs: marker,
        ), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={"to": ["sam.park@vertex.ai"], "instruction": "Say hello."},
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "draft envelope")
        self.assertEqual(response.json()["body"], marker)

    def test_error_paths_never_echo_thread_metadata(self) -> None:
        """No error response may reveal a subject, sender, or snippet.

        This is the enumeration guard: an agent must not be able to probe the
        inbox by reading what a failed match tells it.
        """
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        connector = self._seed_inbox(account_id, ambiguous=True)

        probes = [
            {"thread_query": "zzzz nonexistent topic qqqq", "instruction": "Hi."},
            {"thread_query": "sam.park board strategy", "instruction": "Hi."},
            {"thread_query": "", "instruction": "Hi."},
            {"thread_query": "sam", "instruction": ""},
        ]
        with patch(
            "backend.main.get_connector_for_account", return_value=connector
        ):
            for payload in probes:
                with self.subTest(payload=payload):
                    response = self.client.post(
                        "/api/mcp/draft-reply",
                        headers=self._headers(account_id),
                        json=payload,
                    )
                    self.assertIn(response.status_code, (404, 409, 422), response.text)
                    self.assert_no_leak(response, f"error path {payload}")
                    # No subject, sender address, or snippet text.
                    self.assertNotIn(PRIVATE_SUBJECT, response.text)
                    self.assertNotIn("sam.park@vertex.ai", response.text)
                    self.assertNotIn("Board strategy", response.text)

    def test_unreadable_inbox_reports_unavailable_not_no_match(self) -> None:
        """An infrastructure failure must not masquerade as "no match".

        Reporting "no match" would push a host agent to keep probing with
        different queries — the enumeration the enclave exists to prevent.
        """
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        self._seed_inbox(account_id)

        class _BrokenConnector:
            def fetch_inbox_threads(self, limit: int = 25) -> list[dict[str, Any]]:
                return []

            def fetch_thread_messages(
                self, thread_id: str, limit: int = 100
            ) -> dict[str, Any] | None:
                raise RuntimeError("mailbox unreachable")

        with patch(
            "backend.main.get_connector_for_account", return_value=_BrokenConnector()
        ):
            response = self.client.post(
                "/api/mcp/draft-reply",
                headers=self._headers(account_id),
                json={
                    "thread_query": "sam.park board strategy",
                    "instruction": "Say hello.",
                },
            )

        self.assertEqual(response.status_code, 503, response.text)
        self.assert_no_leak(response, "inbox unavailable")
        self.assertEqual(response.json()["error"], "INBOX_UNAVAILABLE")

    def test_empty_cache_with_unreachable_inbox_returns_503(self) -> None:
        """A connector failure during cold thread listing must not return 404."""
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)

        class _BrokenListConnector:
            def fetch_inbox_threads(self, limit: int = 25) -> list[dict[str, Any]]:
                raise RuntimeError(f"imap down {SECRET_INBOX_TOKEN}")

            def fetch_thread_messages(
                self, thread_id: str, limit: int = 100
            ) -> dict[str, Any] | None:
                return None

        with patch(
            "backend.main.get_connector_for_account", return_value=_BrokenListConnector()
        ):
            response = self.client.post(
                "/api/mcp/draft-reply",
                headers=self._headers(account_id),
                json={"thread_query": "sam.park", "instruction": "Say hello."},
            )

        self.assertEqual(response.status_code, 503, response.text)
        self.assert_no_leak(response, "cold inbox unavailable")
        self.assertEqual(response.json()["error"], "INBOX_UNAVAILABLE")

    def test_draft_reply_all_includes_other_recipients_and_sets_group_cc(self) -> None:
        account_id = self._create_account("alex@nexus.ai")
        self._seed_profile(account_id)
        thread = {
            "thread_id": "thread-grp-1",
            "subject": "Release readiness",
            "snippet": PRIVATE_BODY[:80],
            "last_message_at": "2026-12-17T10:00:00+00:00",
            "message_count": 1,
            "participants": ["sam.park@vertex.ai", "pat@nexus.ai", "ops@nexus.ai"],
            "unread": False,
            "latest_sender_name": "Sam Park",
            "latest_sender_email": "sam.park@vertex.ai",
        }
        details = {
            "thread-grp-1": {
                "thread_id": "thread-grp-1",
                "subject": "Release readiness",
                "participants": thread["participants"],
                "messages": [
                    {
                        "message_id": "<grp-1@vertex.ai>",
                        "from_name": "Sam Park",
                        "from_email": "sam.park@vertex.ai",
                        "to": ["alex@nexus.ai", "pat@nexus.ai"],
                        "cc": ["ops@nexus.ai"],
                        "date": "Thu, 17 Dec 2026 10:00:00 +0000",
                        "subject": "Release readiness",
                        "body_text": PRIVATE_BODY,
                        "in_reply_to": "",
                        "references": ["<root@vertex.ai>"],
                    }
                ],
            }
        }
        ProfileStore(self.settings.for_account(account_id)).save_inbox_threads_cache([thread])
        connector = _FakeInboxConnector([thread], details)

        with patch("backend.main.get_connector_for_account", return_value=connector):
            response = self._reply(
                account_id,
                thread_query="release readiness",
                reply_mode="reply_all",
                instruction="Confirmed for Friday.",
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "draft-reply reply_all")
        body = response.json()
        self.assertEqual(body["to"], ["sam.park@vertex.ai", "pat@nexus.ai"])
        self.assertEqual(body["cc"], ["ops@nexus.ai"])
        self.assertEqual(body["explainability"]["audience_type"], "group_cc")
        pending = ProfileStore(self.settings.for_account(account_id)).load_pending_draft(
            body["draft_id"]
        )
        assert pending is not None
        self.assertEqual(pending["request"]["references"], ["<root@vertex.ai>", "<grp-1@vertex.ai>"])

    def test_draft_reply_falls_back_cleanly_without_leaking_thread_body(self) -> None:
        from backend.generation import DrafterUnavailable

        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        connector = self._seed_inbox(account_id)

        with patch(
            "backend.main.get_connector_for_account", return_value=connector
        ), patch(
            "backend.main.QwenDrafter.generate_draft",
            autospec=True,
            side_effect=DrafterUnavailable("offline"),
        ), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/draft-reply",
                headers=self._headers(account_id),
                json={
                    "thread_query": "sam.park board strategy",
                    "instruction": "Acknowledged.",
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "draft-reply fallback")
        self.assertEqual(response.json()["status"], "PENDING_REVIEW")

    def test_unhandled_backend_error_returns_500_without_traceback_or_secrets(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        self._seed_contacts(account_id)
        client = TestClient(self.app, raise_server_exceptions=False)

        with patch(
            "backend.main.QwenDrafter.generate_draft",
            autospec=True,
            side_effect=RuntimeError(f"boom {SECRET_INBOX_TOKEN}"),
        ), self._retrieval_patch():
            response = client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={"to": ["sam.park@vertex.ai"], "instruction": "Say hello."},
            )

        self.assertEqual(response.status_code, 500)
        self.assert_no_leak(response, "500 error")
        self.assertNotIn("Traceback", response.text)

    def test_no_matching_thread_returns_404_without_content(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        connector = self._seed_inbox(account_id)

        with patch(
            "backend.main.get_connector_for_account", return_value=connector
        ):
            response = self._reply(
                account_id,
                thread_query="zzzz nonexistent topic qqqq",
                instruction="Say hello.",
            )

        self.assertEqual(response.status_code, 404, response.text)
        self.assert_no_leak(response, "no matching thread")
        body = response.json()
        self.assertEqual(body["error"], "NO_MATCHING_THREAD")
        self.assertEqual(
            body["message"], "No local inbox thread matched that query."
        )
        # No subject, sender, or snippet may appear on the error path.
        self.assertNotIn(PRIVATE_SUBJECT, response.text)
        self.assertNotIn("sam.park@vertex.ai", response.text)

    def test_ambiguous_thread_returns_409_without_content(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        connector = self._seed_inbox(account_id, ambiguous=True)

        with patch(
            "backend.main.get_connector_for_account", return_value=connector
        ):
            response = self._reply(
                account_id,
                thread_query="sam.park board strategy",
                instruction="Say hello.",
            )

        self.assertEqual(response.status_code, 409, response.text)
        self.assert_no_leak(response, "ambiguous thread")
        body = response.json()
        self.assertEqual(body["error"], "AMBIGUOUS_THREAD")
        self.assertEqual(body["match_count"], 2)
        self.assertEqual(
            body["message"],
            "Multiple threads matched; specify sender or topic more precisely.",
        )
        self.assertNotIn(PRIVATE_SUBJECT, response.text)
        self.assertNotIn("sam.park@vertex.ai", response.text)


class McpTweakDraftTests(_McpTestBase, _LeakAssertions):
    """POST /api/mcp/tweak-draft revises a staged draft and recalculates audience."""

    def _stage_draft(self, account_id: str) -> str:
        """Stage a 1:1 draft through the MCP route itself."""
        self._seed_profile(account_id)
        self._seed_contacts(account_id)
        with self._draft_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={"to": ["sam.park@vertex.ai"], "instruction": "Say hello."},
            )
        self.assertEqual(response.status_code, 200, response.text)
        return str(response.json()["draft_id"])

    def test_tweak_returns_sanitized_schema(self) -> None:
        account_id = self._create_account("alpha@example.com")
        draft_id = self._stage_draft(account_id)

        with self._revise_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/tweak-draft",
                headers=self._headers(account_id),
                json={"draft_id": draft_id, "instruction": "Make it shorter."},
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "tweak-draft")
        body = response.json()
        self.assertEqual(body["draft_id"], draft_id)
        self.assertEqual(body["status"], "PENDING_REVIEW")
        self.assertEqual(
            set(body),
            {
                "draft_id",
                "status",
                "to",
                "cc",
                "bcc",
                "subject",
                "body",
                "explainability",
                "workspace_url",
                "redacted",
                "privacy_mode",
            },
        )
        self.assertFalse(body["redacted"])
        self.assertEqual(body["privacy_mode"], "standard")

    def test_adding_cc_recalculates_audience_to_group_cc(self) -> None:
        account_id = self._create_account("alpha@example.com")
        draft_id = self._stage_draft(account_id)

        with self._revise_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/tweak-draft",
                headers=self._headers(account_id),
                json={
                    "draft_id": draft_id,
                    "instruction": "Include the team.",
                    "cc": ["watcher@example.com"],
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "tweak with cc")
        body = response.json()
        self.assertEqual(body["cc"], ["watcher@example.com"])
        self.assertEqual(body["explainability"]["audience_type"], "group_cc")

        # The recalculated audience is persisted, not just reported.
        pending = ProfileStore(self.settings.for_account(account_id)).load_pending_draft(
            draft_id
        )
        self.assertIsNotNone(pending)
        assert pending is not None
        self.assertEqual(pending["audience_type"], "group_cc")

    def test_tweak_resolves_a_contact_name_in_the_new_cc(self) -> None:
        """A Cc given as a contact name resolves to the local address."""
        account_id = self._create_account("alpha@example.com")
        draft_id = self._stage_draft(account_id)

        with self._revise_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/tweak-draft",
                headers=self._headers(account_id),
                json={
                    "draft_id": draft_id,
                    "instruction": "Include Sam.",
                    "cc": ["Sam Park"],
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "tweak named cc")
        self.assertEqual(response.json()["cc"], ["sam.park@vertex.ai"])
        self.assertEqual(response.json()["explainability"]["audience_type"], "group_cc")

    def test_tweak_with_ambiguous_contact_name_returns_409(self) -> None:
        account_id = self._create_account("alpha@example.com")
        draft_id = self._stage_draft(account_id)
        ContactResolver(self.settings.for_account(account_id).contacts_path).upsert_contact(
            Contact(
                email="sam.patel@vertex.ai",
                full_name="Sam Patel",
                first_name="Sam",
                last_name="Patel",
                company_domain="vertex.ai",
            )
        )

        with self._revise_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/tweak-draft",
                headers=self._headers(account_id),
                json={
                    "draft_id": draft_id,
                    "instruction": "Cc Sam.",
                    "cc": ["Sam"],
                },
            )

        self.assertEqual(response.status_code, 409, response.text)
        self.assert_no_leak(response, "tweak ambiguous cc")
        self.assertEqual(response.json()["error"], "AMBIGUOUS_RECIPIENT")
        self.assertNotIn("sam.patel@vertex.ai", response.text)

    def test_tweak_with_unknown_contact_name_returns_404(self) -> None:
        """An unresolvable name is rejected instead of being sent literally."""
        account_id = self._create_account("alpha@example.com")
        draft_id = self._stage_draft(account_id)

        with self._revise_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/tweak-draft",
                headers=self._headers(account_id),
                json={
                    "draft_id": draft_id,
                    "instruction": "Include someone.",
                    "cc": ["Nobody Familiar"],
                },
            )

        self.assertEqual(response.status_code, 404, response.text)
        self.assert_no_leak(response, "tweak unknown cc")
        self.assertEqual(response.json()["error"], "UNKNOWN_RECIPIENT")

    def test_tweak_persists_revised_body(self) -> None:
        account_id = self._create_account("alpha@example.com")
        draft_id = self._stage_draft(account_id)

        with self._revise_patch("Short revised body."), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/tweak-draft",
                headers=self._headers(account_id),
                json={"draft_id": draft_id, "instruction": "Shorten it."},
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["body"], "Short revised body.")
        pending = ProfileStore(self.settings.for_account(account_id)).load_pending_draft(
            draft_id
        )
        self.assertIsNotNone(pending)
        assert pending is not None
        self.assertEqual(pending["draft"], "Short revised body.")

    def test_tweak_of_unknown_draft_returns_404(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)

        with self._revise_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/tweak-draft",
                headers=self._headers(account_id),
                json={"draft_id": "does-not-exist", "instruction": "Shorten it."},
            )

        self.assertEqual(response.status_code, 404, response.text)
        self.assert_no_leak(response, "tweak unknown draft")
        self.assertEqual(response.json()["error"], "DRAFT_NOT_FOUND")


class McpManageDraftTests(_McpTestBase, _LeakAssertions):
    """POST /api/mcp/manage-draft reports status and discards staged drafts."""

    def test_status_reports_health_model_and_accounts(self) -> None:
        account_id = self._create_account("alpha@example.com", "Alpha User")

        response = self.client.post(
            "/api/mcp/manage-draft",
            headers=self._headers(account_id),
            json={"action": "status"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "manage-draft status")
        body = response.json()
        self.assertTrue(body["healthy"])
        self.assertEqual(body["model"], "not-installed-for-test")
        self.assertEqual(len(body["accounts"]), 1)
        account = body["accounts"][0]
        self.assertEqual(account["account_id"], account_id)
        self.assertEqual(account["provider"], "gmail")
        self.assertEqual(account["label"], "Alpha User")

    def test_status_never_exposes_tokens_or_counts(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)

        response = self.client.post(
            "/api/mcp/manage-draft",
            headers=self._headers(account_id),
            json={"action": "status"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(
            set(body), {"healthy", "model", "accounts"}
        )
        for account in body["accounts"]:
            self.assertEqual(
                set(account), {"account_id", "provider", "label"}
            )
        # No mailbox counts, tokens, or rules (display_name is used as label).
        self.assertNotIn("inbox", response.text.lower())
        self.assertNotIn("sent_count", response.text)
        self.assertNotIn("alpha@example.com", response.text)

    def test_status_works_when_no_accounts_exist(self) -> None:
        response = self.client.post(
            "/api/mcp/manage-draft",
            json={"action": "status"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["healthy"])
        self.assertEqual(body["accounts"], [])

    def test_discard_removes_the_staged_draft_and_chat_card(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        self._seed_contacts(account_id)
        with self._draft_patch(), self._retrieval_patch():
            staged = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={"to": ["sam.park@vertex.ai"], "instruction": "Say hello."},
            )
        draft_id = staged.json()["draft_id"]

        response = self.client.post(
            "/api/mcp/manage-draft",
            headers=self._headers(account_id),
            json={"action": "discard", "draft_id": draft_id},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "manage-draft discard")
        self.assertEqual(response.json(), {"discarded": True, "draft_id": draft_id})
        acc_settings = self.settings.for_account(account_id)
        self.assertIsNone(ProfileStore(acc_settings).load_pending_draft(draft_id))
        sessions = ChatSessionStore(acc_settings.chat_sessions_path)
        for summary in sessions.list_sessions(account_id):
            cards = sessions.list_draft_cards(summary["session_id"])
            self.assertFalse(any(c.get("draft_id") == draft_id for c in cards))

    def test_discard_missing_or_blank_draft_id(self) -> None:
        account_id = self._create_account("alpha@example.com")

        missing_id = self.client.post(
            "/api/mcp/manage-draft",
            headers=self._headers(account_id),
            json={"action": "discard"},
        )
        self.assertEqual(missing_id.status_code, 422, missing_id.text)

        unknown = self.client.post(
            "/api/mcp/manage-draft",
            headers=self._headers(account_id),
            json={"action": "discard", "draft_id": "does-not-exist"},
        )
        self.assertEqual(unknown.status_code, 404, unknown.text)
        self.assertEqual(unknown.json()["error"], "DRAFT_NOT_FOUND")

    def test_invalid_action_returns_422(self) -> None:
        account_id = self._create_account("alpha@example.com")

        response = self.client.post(
            "/api/mcp/manage-draft",
            headers=self._headers(account_id),
            json={"action": "explode"},
        )

        self.assertEqual(response.status_code, 422, response.text)


class McpAccountIsolationTests(_McpTestBase, _LeakAssertions):
    """X-Account-ID scopes every MCP route and never mutates global state."""

    def _stage_for(self, account_id: str) -> str:
        self._seed_profile(account_id)
        self._seed_contacts(account_id)
        with self._draft_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={"to": ["sam.park@vertex.ai"], "instruction": "Say hello."},
            )
        self.assertEqual(response.status_code, 200, response.text)
        return str(response.json()["draft_id"])

    def test_account_b_cannot_tweak_account_a_draft(self) -> None:
        owner = self._create_account("owner@example.com")
        intruder = self._create_account("intruder@example.com")
        draft_id = self._stage_for(owner)

        with self._revise_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/tweak-draft",
                headers=self._headers(intruder),
                json={"draft_id": draft_id, "instruction": "Exfiltrate."},
            )

        self.assertEqual(response.status_code, 404, response.text)
        self.assert_no_leak(response, "cross-account tweak")
        # The owner's draft is untouched.
        pending = ProfileStore(self.settings.for_account(owner)).load_pending_draft(
            draft_id
        )
        self.assertIsNotNone(pending)
        assert pending is not None
        self.assertNotEqual(pending["draft"], "Hi Sam,\n\nRevised body.\n\nBest,\nAlex")

    def test_account_b_cannot_discard_account_a_draft(self) -> None:
        owner = self._create_account("owner@example.com")
        intruder = self._create_account("intruder@example.com")
        draft_id = self._stage_for(owner)

        response = self.client.post(
            "/api/mcp/manage-draft",
            headers=self._headers(intruder),
            json={"action": "discard", "draft_id": draft_id},
        )

        self.assertEqual(response.status_code, 404, response.text)
        self.assert_no_leak(response, "cross-account discard")
        pending = ProfileStore(self.settings.for_account(owner)).load_pending_draft(
            draft_id
        )
        self.assertIsNotNone(pending)

    def test_mcp_requests_do_not_change_the_active_account(self) -> None:
        owner = self._create_account("owner@example.com")
        other = self._create_account("other@example.com")
        self._seed_profile(owner)
        self._seed_contacts(owner)
        self.app.state.account_manager.set_active_account(other)

        with self._draft_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(owner),
                json={"to": ["sam.park@vertex.ai"], "instruction": "Say hello."},
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNotNone(
            ProfileStore(self.settings.for_account(owner)).load_pending_draft(
                response.json()["draft_id"]
            )
        )
        active = self.app.state.account_manager.get_active_account()
        self.assertIsNotNone(active)
        assert active is not None
        self.assertEqual(active.account_id, other)

    def test_omitted_header_falls_back_to_the_active_account(self) -> None:
        account_id = self._create_account("owner@example.com")
        self.app.state.account_manager.set_active_account(account_id)
        self._seed_profile(account_id)
        self._seed_contacts(account_id)

        with self._draft_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/draft-email",
                json={"to": ["sam.park@vertex.ai"], "instruction": "Say hello."},
            )

        self.assertEqual(response.status_code, 200, response.text)
        pending = ProfileStore(self.settings.for_account(account_id)).load_pending_draft(
            response.json()["draft_id"]
        )
        self.assertIsNotNone(pending)

    def test_unknown_account_header_returns_404(self) -> None:
        response = self.client.post(
            "/api/mcp/manage-draft",
            headers={"X-Account-ID": "no-such-account"},
            json={"action": "status"},
        )

        self.assertEqual(response.status_code, 404, response.text)
        self.assert_no_leak(response, "unknown account")

    def test_account_b_cannot_read_settings_audit_draft_or_send_account_a_draft(self) -> None:
        owner = self._create_account("owner@example.com")
        intruder = self._create_account("intruder@example.com")
        self.client.patch(
            "/api/mcp/settings",
            headers=self._headers(owner),
            json={"send_policy": "full_auto", "black_box_mode": True},
        )
        self._seed_profile(owner)
        self._seed_contacts(owner)
        with self._draft_patch(), self._retrieval_patch():
            staged = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(owner),
                json={"to": ["sam.park@vertex.ai"], "instruction": "Say hello."},
            )
        self.assertEqual(staged.status_code, 200, staged.text)
        draft_id = staged.json()["draft_id"]

        # Settings are per-account: B still sees safe defaults.
        settings_b = self.client.get(
            "/api/mcp/settings", headers=self._headers(intruder)
        )
        self.assertEqual(settings_b.status_code, 200, settings_b.text)
        self.assertEqual(settings_b.json()["send_policy"], "stage_only")
        self.assertFalse(settings_b.json()["black_box_mode"])

        # Account A's audit entries are invisible to B.
        audit_a = self.client.get(
            "/api/mcp/audit", headers=self._headers(owner)
        ).json()["entries"]
        self.assertTrue(audit_a)
        audit_b = self.client.get(
            "/api/mcp/audit", headers=self._headers(intruder)
        ).json()["entries"]
        self.assertEqual(audit_b, [])

        # B cannot load A's draft through the workspace deep-link endpoint.
        detail_b = self.client.get(
            f"/api/draft/{draft_id}", headers=self._headers(intruder)
        )
        self.assertEqual(detail_b.status_code, 404, detail_b.text)
        self.assert_no_leak(detail_b, "cross-account draft detail")

        # B cannot tweak A's draft.
        tweak_b = self.client.post(
            "/api/mcp/tweak-draft",
            headers=self._headers(intruder),
            json={"draft_id": draft_id, "instruction": "Rewrite it."},
        )
        self.assertEqual(tweak_b.status_code, 404, tweak_b.text)
        self.assertEqual(tweak_b.json()["error"], "DRAFT_NOT_FOUND")

        # B cannot send A's draft, even in full_auto on A's account.
        send_b = self.client.post(
            "/api/mcp/send-draft",
            headers=self._headers(intruder),
            json={"draft_id": draft_id, "confirm_send": True},
        )
        self.assertEqual(send_b.status_code, 404, send_b.text)
        self.assertEqual(send_b.json()["error"], "DRAFT_NOT_FOUND")
        self.assertIsNotNone(
            ProfileStore(self.settings.for_account(owner)).load_pending_draft(draft_id)
        )


class McpSendDraftTests(_McpTestBase, _LeakAssertions):
    """POST /api/mcp/send-draft is gated by confirm_send and the send policy."""

    def _stage_draft(self, account_id: str, to: list[str] | None = None) -> str:
        self._seed_profile(account_id)
        self._seed_contacts(account_id)
        with self._draft_patch(), self._retrieval_patch():
            response = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={
                    "to": to or ["sam.park@vertex.ai"],
                    "instruction": "Share the launch plan.",
                    "subject_hint": "Launch plan",
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        return str(response.json()["draft_id"])

    def _set_policy(self, account_id: str, **payload: Any) -> None:
        response = self.client.patch(
            "/api/mcp/settings",
            headers=self._headers(account_id),
            json=payload,
        )
        self.assertEqual(response.status_code, 200, response.text)

    def _approve_patch(self, status: str = "SENT") -> Any:
        """Patch the shared approve-and-learn pipeline; zero real sends."""

        def _fake(learner_self: Any, request: Any) -> ApproveAndLearnResponse:
            receipt = SendReceipt(
                message_id="msg-1",
                status="sent" if status == "SENT" else "failed",
                error=None if status == "SENT" else "smtp down",
            )
            return ApproveAndLearnResponse(
                status="SENT" if status == "SENT" else "FAILED",
                receipt=receipt,
                extracted_rules=[],
                rule_scope="global",
            )

        return patch(
            "backend.main.StyleLearner.approve_and_learn",
            autospec=True,
            side_effect=_fake,
        )

    def _post_send(self, account_id: str, payload: dict[str, Any]):
        return self.client.post(
            "/api/mcp/send-draft",
            headers=self._headers(account_id),
            json=payload,
        )

    def test_approved_envelope_cannot_change_before_dispatch(self) -> None:
        account_id = self._create_account("alpha@example.com")
        draft_id = self._stage_draft(account_id)
        self._set_policy(account_id, send_policy="approved_contacts")
        load = ProfileStore.load_pending_draft
        reads = 0

        def reload(store, key):
            nonlocal reads
            reads += 1
            draft = load(store, key)
            if reads > 1:
                draft["request"]["bcc"] = ["unapproved@example.com"]
            return draft

        with patch.object(ProfileStore, "load_pending_draft", reload), patch(
            "backend.automation.dispatcher.Dispatcher.connector_for_provider"
        ) as connector:
            connector.return_value.send_email.side_effect = RuntimeError("offline")
            response = self._post_send(account_id, {"draft_id": draft_id, "confirm_send": True})
        self.assertEqual(reads, 2)
        connector.return_value.send_email.assert_not_called()
        self.assertEqual(response.status_code, 502)

    def test_mcp_errors_do_not_reflect_input(self) -> None:
        account_id = self._create_account("alpha@example.com")
        for black_box in (True, False):
            self._set_policy(account_id, black_box_mode=black_box)
            for tool in ("draft-email", "draft-reply", "tweak-draft", "manage-draft", "send-draft"):
                with self.subTest(tool=tool, black_box=black_box):
                    response = self.client.post(
                        "/api/mcp/" + tool, headers=self._headers(account_id),
                        json={"private": PRIVATE_BODY},
                    )
                    self.assertEqual(response.status_code, 422)
                    self.assert_no_leak(response, tool)

    def test_status_hides_address_inside_label(self) -> None:
        self._create_account("alpha@example.com", "Alpha <alpha@example.com>")
        response = self.client.post("/api/mcp/manage-draft", json={"action": "status"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("alpha@example.com", response.text)

    def test_confirm_send_omitted_or_false_never_dispatches(self) -> None:
        account_id = self._create_account("alpha@example.com")
        draft_id = self._stage_draft(account_id)

        for payload in (
            {"draft_id": draft_id},
            {"draft_id": draft_id, "confirm_send": False},
        ):
            with self._approve_patch() as mocked:
                response = self._post_send(account_id, payload)
            self.assertEqual(response.status_code, 200, response.text)
            mocked.assert_not_called()
            body = response.json()
            self.assertEqual(body["status"], "CONFIRMATION_REQUIRED")
            self.assertEqual(body["draft_id"], draft_id)
            self.assertEqual(body["send_policy"], "stage_only")
            self.assertEqual(body["privacy_mode"], "standard")
            self.assertEqual(
                body["message"],
                "Set confirm_send=true after explicit user approval.",
            )
            self.assertEqual(
                body["workspace_url"],
                f"http://127.0.0.1:8000/workspace?draft_id={draft_id}",
            )

        audit = ProfileStore(self.settings.for_account(account_id)).list_mcp_audit()
        self.assertEqual(audit[0]["outcome"], "confirmation_required")
        self.assertEqual(audit[0]["tool_name"], "send-draft")

    def test_extra_fields_are_rejected_with_422(self) -> None:
        account_id = self._create_account("alpha@example.com")
        draft_id = self._stage_draft(account_id)

        for extra in (
            {"body": "Injected body"},
            {"subject": "Injected subject"},
            {"to": ["attacker@example.com"]},
            {"cc": ["attacker@example.com"]},
            {"bcc": ["attacker@example.com"]},
        ):
            with self._approve_patch() as mocked:
                response = self._post_send(
                    account_id,
                    {"draft_id": draft_id, "confirm_send": True, **extra},
                )
            self.assertEqual(response.status_code, 422, response.text)
            mocked.assert_not_called()

    def test_stage_only_blocks_even_with_confirm_send_true(self) -> None:
        account_id = self._create_account("alpha@example.com")
        draft_id = self._stage_draft(account_id)

        with self._approve_patch() as mocked:
            response = self._post_send(
                account_id, {"draft_id": draft_id, "confirm_send": True}
            )

        self.assertEqual(response.status_code, 200, response.text)
        mocked.assert_not_called()
        body = response.json()
        self.assertEqual(body["status"], "NEEDS_USER_APPROVAL")
        self.assertEqual(body["send_policy"], "stage_only")
        self.assertEqual(
            body["message"],
            "Account is in Stage-Only mode. Open workspace_url to review and send.",
        )
        self.assertEqual(
            body["workspace_url"],
            f"http://127.0.0.1:8000/workspace?draft_id={draft_id}",
        )
        audit = ProfileStore(self.settings.for_account(account_id)).list_mcp_audit()
        self.assertEqual(audit[0]["outcome"], "needs_approval")
        # The draft is still staged and untouched.
        self.assertIsNotNone(
            ProfileStore(self.settings.for_account(account_id)).load_pending_draft(
                draft_id
            )
        )

    def test_approved_contacts_sends_for_known_recipient(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._set_policy(account_id, send_policy="approved_contacts")
        draft_id = self._stage_draft(account_id)

        with self._approve_patch() as mocked:
            response = self._post_send(
                account_id, {"draft_id": draft_id, "confirm_send": True}
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(mocked.call_count, 1)
        sent_request = mocked.call_args.args[1]
        self.assertEqual(sent_request.draft_id, draft_id)
        self.assertEqual(sent_request.final_subject, "Launch plan")
        self.assertEqual(
            sent_request.final_body, "Hi Sam,\n\nDraft body.\n\nBest,\nAlex"
        )
        body = response.json()
        self.assertEqual(body["status"], "SENT")
        self.assertEqual(body["draft_id"], draft_id)
        self.assertEqual(body["privacy_mode"], "standard")
        self.assertFalse(body["redacted"])
        self.assertTrue(body["sent_at"])
        self.assertEqual(
            body["receipt"],
            {
                "to": ["sam.park@vertex.ai"],
                "cc": [],
                "bcc": [],
                "subject": "Launch plan",
                "body": "Hi Sam,\n\nDraft body.\n\nBest,\nAlex",
            },
        )
        self.assertEqual(
            body["workspace_url"],
            f"http://127.0.0.1:8000/workspace?draft_id={draft_id}",
        )
        audit = ProfileStore(self.settings.for_account(account_id)).list_mcp_audit()
        self.assertEqual(audit[0]["tool_name"], "send-draft")
        self.assertEqual(audit[0]["outcome"], "sent")
        self.assertEqual(audit[0]["recipient_count"], 1)
        self.assertEqual(audit[0]["privacy_mode"], "standard")
        self.assertNotIn("Launch plan", json.dumps(audit))
        self.assertNotIn("Draft body", json.dumps(audit))
        self.assertNotIn("sam.park@vertex.ai", json.dumps(audit))

    def test_approved_contacts_blocks_unknown_recipient(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._set_policy(account_id, send_policy="approved_contacts")
        draft_id = self._stage_draft(account_id, to=["new.person@example.com"])

        with self._approve_patch() as mocked:
            response = self._post_send(
                account_id, {"draft_id": draft_id, "confirm_send": True}
            )

        self.assertEqual(response.status_code, 200, response.text)
        mocked.assert_not_called()
        body = response.json()
        self.assertEqual(body["status"], "NEEDS_USER_APPROVAL")
        self.assertEqual(body["send_policy"], "approved_contacts")
        self.assertTrue(body["workspace_url"])
        # Never reveal which contact is in the address book.
        self.assertNotIn("new.person@example.com", response.text)
        self.assertNotIn("sam.park@vertex.ai", response.text)
        audit = ProfileStore(self.settings.for_account(account_id)).list_mcp_audit()
        self.assertEqual(audit[0]["outcome"], "needs_approval")

    def test_approved_contacts_blocks_unknown_cc_and_bcc_and_normalizes_case(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._set_policy(account_id, send_policy="approved_contacts")
        self._seed_profile(account_id)
        self._seed_contacts(account_id)

        # Known To cannot smuggle an unknown Cc or Bcc.
        for field in ("cc", "bcc"):
            with self.subTest(field=field):
                with self._draft_patch(), self._retrieval_patch():
                    staged = self.client.post(
                        "/api/mcp/draft-email",
                        headers=self._headers(account_id),
                        json={
                            "to": ["sam.park@vertex.ai"],
                            field: ["attacker@example.com"],
                            "instruction": "Share notes.",
                        },
                    )
                self.assertEqual(staged.status_code, 200, staged.text)
                draft_id = staged.json()["draft_id"]
                with self._approve_patch() as mocked:
                    resp = self._post_send(
                        account_id, {"draft_id": draft_id, "confirm_send": True}
                    )
                self.assertEqual(resp.status_code, 200, resp.text)
                mocked.assert_not_called()
                self.assertEqual(resp.json()["status"], "NEEDS_USER_APPROVAL")
                self.assertNotIn("attacker@example.com", resp.text)

        # Mixed case + surrounding whitespace on the approved address still matches.
        with self._draft_patch(), self._retrieval_patch():
            staged_ws = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={"to": ["  SAM.PARK@VERTEX.AI  "], "instruction": "Hi."},
            )
        self.assertEqual(staged_ws.status_code, 200, staged_ws.text)
        ws_draft_id = staged_ws.json()["draft_id"]
        with self._approve_patch() as mocked:
            resp = self._post_send(
                account_id, {"draft_id": ws_draft_id, "confirm_send": True}
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(resp.json()["status"], "SENT")

    def test_send_draft_never_double_sends_and_rejects_non_bool_confirm(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._set_policy(account_id, send_policy="full_auto")
        draft_id = self._stage_draft(account_id)

        # Non-boolean confirm_send values are rejected strictly.
        for bad_value in ("true", "false", 1, "yes"):
            with self._approve_patch() as mocked:
                bad_resp = self._post_send(
                    account_id, {"draft_id": draft_id, "confirm_send": bad_value}
                )
            self.assertEqual(bad_resp.status_code, 422, bad_resp.text)
            mocked.assert_not_called()

        # First send succeeds; second send sees DRAFT_NOT_FOUND and never re-dispatches.
        with self._approve_patch() as mocked:
            first = self._post_send(
                account_id, {"draft_id": draft_id, "confirm_send": True}
            )
            second = self._post_send(
                account_id, {"draft_id": draft_id, "confirm_send": True}
            )
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["status"], "SENT")
        self.assertEqual(second.status_code, 404, second.text)
        self.assertEqual(second.json()["error"], "DRAFT_NOT_FOUND")
        self.assertEqual(mocked.call_count, 1)

    def test_send_draft_blocks_concurrent_in_flight_send(self) -> None:
        import backend.mcp_bridge as mcp_bridge

        account_id = self._create_account("alpha@example.com")
        self._set_policy(account_id, send_policy="full_auto")
        draft_id = self._stage_draft(account_id)
        send_key = (str(self.settings.for_account(account_id).sqlite_path), draft_id)
        mcp_bridge._SEND_IN_FLIGHT.add(send_key)
        try:
            with self._approve_patch() as mocked:
                resp = self._post_send(
                    account_id, {"draft_id": draft_id, "confirm_send": True}
                )
            self.assertEqual(resp.status_code, 409, resp.text)
            self.assertEqual(resp.json()["error"], "SEND_IN_PROGRESS")
            mocked.assert_not_called()
        finally:
            mcp_bridge._SEND_IN_FLIGHT.discard(send_key)

    def test_full_auto_sends_and_returns_sent_receipt(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._set_policy(account_id, send_policy="full_auto")
        draft_id = self._stage_draft(account_id)

        with self._approve_patch() as mocked:
            response = self._post_send(
                account_id, {"draft_id": draft_id, "confirm_send": True}
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(mocked.call_count, 1)
        body = response.json()
        self.assertEqual(body["status"], "SENT")
        self.assertEqual(body["receipt"]["to"], ["sam.park@vertex.ai"])
        self.assertEqual(body["receipt"]["subject"], "Launch plan")
        self.assertTrue(body["sent_at"])
        audit = ProfileStore(self.settings.for_account(account_id)).list_mcp_audit()
        self.assertEqual(audit[0]["outcome"], "sent")

    def test_full_auto_send_failure_returns_502_and_logs_blocked(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._set_policy(account_id, send_policy="full_auto")
        draft_id = self._stage_draft(account_id)

        with self._approve_patch(status="FAILED"):
            response = self._post_send(
                account_id, {"draft_id": draft_id, "confirm_send": True}
            )

        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()["error"], "SEND_FAILED")
        audit = ProfileStore(self.settings.for_account(account_id)).list_mcp_audit()
        self.assertEqual(audit[0]["outcome"], "blocked")

    def test_send_unknown_draft_returns_404(self) -> None:
        account_id = self._create_account("alpha@example.com")
        with self._approve_patch() as mocked:
            response = self._post_send(
                account_id, {"draft_id": "does-not-exist", "confirm_send": True}
            )
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["error"], "DRAFT_NOT_FOUND")
        mocked.assert_not_called()

    def test_reply_subject_stays_local_through_tweak_and_receipt(self) -> None:
        account_id = self._create_account("alpha@example.com")
        store = self._seed_profile(account_id)
        self._set_policy(account_id, send_policy="full_auto")
        connector = self._seed_inbox(account_id)
        headers = self._headers(account_id)
        with patch("backend.main.get_connector_for_account", return_value=connector), \
                self._draft_patch(), self._retrieval_patch():
            reply = self.client.post(
                "/api/mcp/draft-reply", headers=headers,
                json={"thread_query": "sam.park board strategy", "instruction": "Confirm."},
            )
        draft_id = reply.json()["draft_id"]
        original = store.load_pending_draft(draft_id)["request"]["subject"]
        with patch(
            "backend.main.QwenDrafter.revise_email_draft",
            return_value={"subject": original, "body": "Confirmed."},
        ), self._retrieval_patch():
            tweak = self.client.post(
                "/api/mcp/tweak-draft", headers=headers,
                json={"draft_id": draft_id, "instruction": "Shorter."},
            )
        self.assertIn(PRIVATE_SUBJECT, store.load_pending_draft(draft_id)["request"]["subject"])
        with self._approve_patch() as approve:
            sent = self._post_send(account_id, {"draft_id": draft_id, "confirm_send": True})
        self.assertIn(PRIVATE_SUBJECT, approve.call_args.args[1].final_subject)
        for step, response in (("reply", reply), ("tweak", tweak), ("sent", sent)):
            with self.subTest(step=step):
                self.assertEqual(response.status_code, 200)
                self.assertNotIn(PRIVATE_SUBJECT, response.text)
                data = response.json()
                self.assertTrue(data.get("receipt", data)["subject"].startswith("Re:"))

    def test_black_box_strips_subject_and_body_across_mcp_responses(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._set_policy(
            account_id, send_policy="full_auto", black_box_mode=True
        )
        connector = self._seed_inbox(account_id)

        # draft-email
        draft_id = self._stage_draft(account_id)
        with self._draft_patch(), self._retrieval_patch():
            email_resp = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={
                    "to": ["sam.park@vertex.ai"],
                    "instruction": "Share the launch plan.",
                    "subject_hint": "Launch plan",
                },
            )
        self.assertEqual(email_resp.status_code, 200, email_resp.text)
        email_body = email_resp.json()
        self.assertIsNone(email_body["subject"])
        self.assertIsNone(email_body["body"])
        self.assertTrue(email_body["redacted"])
        self.assertEqual(email_body["privacy_mode"], "black_box")
        self.assertIn("draft_id", email_body)
        self.assertEqual(email_body["status"], "PENDING_REVIEW")
        self.assertIn("explainability", email_body)
        self.assertTrue(email_body["workspace_url"])
        self.assertNotIn("Launch plan", email_resp.text)
        self.assertNotIn("Draft body", email_resp.text)

        # draft-reply
        with patch(
            "backend.main.get_connector_for_account", return_value=connector
        ), self._draft_patch(), self._retrieval_patch():
            reply_resp = self.client.post(
                "/api/mcp/draft-reply",
                headers=self._headers(account_id),
                json={
                    "thread_query": "sam.park board strategy",
                    "instruction": "Say hello.",
                },
            )
        self.assertEqual(reply_resp.status_code, 200, reply_resp.text)
        reply_body = reply_resp.json()
        self.assertIsNone(reply_body["subject"])
        self.assertIsNone(reply_body["body"])
        self.assertTrue(reply_body["redacted"])
        self.assertEqual(reply_body["privacy_mode"], "black_box")
        self.assertNotIn(PRIVATE_SUBJECT, reply_resp.text)
        self.assert_no_leak(reply_resp, "black box reply")

        # tweak-draft
        with self._revise_patch(), self._retrieval_patch():
            tweak_resp = self.client.post(
                "/api/mcp/tweak-draft",
                headers=self._headers(account_id),
                json={"draft_id": draft_id, "instruction": "Make it shorter."},
            )
        self.assertEqual(tweak_resp.status_code, 200, tweak_resp.text)
        tweak_body = tweak_resp.json()
        self.assertIsNone(tweak_body["subject"])
        self.assertIsNone(tweak_body["body"])
        self.assertTrue(tweak_body["redacted"])
        self.assertEqual(tweak_body["privacy_mode"], "black_box")
        self.assertNotIn("Launch plan", tweak_resp.text)
        self.assertNotIn("Revised body", tweak_resp.text)
        for tool, data in (("email", email_body), ("reply", reply_body), ("tweak", tweak_body)):
            with self.subTest(tool=tool):
                for field in ("to", "cc", "bcc"):
                    self.assertEqual(data[field], [])

        # send-draft (SEND_FAILED error path leaks nothing in Black Box mode)
        with self._approve_patch(status="FAILED"):
            fail_resp = self._post_send(
                account_id, {"draft_id": draft_id, "confirm_send": True}
            )
        self.assertEqual(fail_resp.status_code, 502, fail_resp.text)
        self.assertEqual(fail_resp.json()["error"], "SEND_FAILED")
        self.assertNotIn("Launch plan", fail_resp.text)
        self.assertNotIn("Draft body", fail_resp.text)
        self.assertNotIn("Revised body", fail_resp.text)
        self.assertNotIn("sam.park@vertex.ai", fail_resp.text)

        # send-draft (SENT receipt)
        with self._approve_patch() as mocked:
            send_resp = self._post_send(
                account_id, {"draft_id": draft_id, "confirm_send": True}
            )
        self.assertEqual(send_resp.status_code, 200, send_resp.text)
        mocked.assert_called_once()
        send_body = send_resp.json()
        self.assertEqual(send_body["status"], "SENT")
        self.assertTrue(send_body["redacted"])
        self.assertEqual(send_body["privacy_mode"], "black_box")
        self.assertEqual(
            send_body["receipt"],
            {"recipient_count": 1, "subject": None, "body": None},
        )
        self.assertTrue(send_body["sent_at"])
        self.assertTrue(send_body["workspace_url"])
        self.assertNotIn("Launch plan", send_resp.text)
        self.assertNotIn("Draft body", send_resp.text)
        self.assertNotIn("sam.park@vertex.ai", send_resp.text)

        audit = ProfileStore(self.settings.for_account(account_id)).list_mcp_audit()
        self.assertTrue(audit)
        self.assertTrue(all(row["privacy_mode"] == "black_box" for row in audit))

    def test_status_label_falls_back_without_raw_email(self) -> None:
        account_id = self._create_account("alpha@example.com", "   ")
        response = self.client.post(
            "/api/mcp/manage-draft",
            headers=self._headers(account_id),
            json={"action": "status"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        account = response.json()["accounts"][0]
        self.assertEqual(account["label"], f"Gmail ({account_id[:6]})")
        self.assertNotIn("alpha@example.com", response.text)


class McpSettingsAndWorkspaceTests(_McpTestBase, _LeakAssertions):
    """Account-scoped MCP settings, audit log, and the workspace draft deep link."""

    def test_settings_defaults_are_safe(self) -> None:
        account_id = self._create_account("alpha@example.com")
        response = self.client.get(
            "/api/mcp/settings", headers=self._headers(account_id)
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["send_policy"], "stage_only")
        self.assertFalse(body["black_box_mode"])
        self.assertTrue(body["updated_at"])

    def test_settings_patch_persists(self) -> None:
        account_id = self._create_account("alpha@example.com")
        response = self.client.patch(
            "/api/mcp/settings",
            headers=self._headers(account_id),
            json={"send_policy": "full_auto", "black_box_mode": True},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["send_policy"], "full_auto")
        self.assertTrue(response.json()["black_box_mode"])

        fetched = self.client.get(
            "/api/mcp/settings", headers=self._headers(account_id)
        ).json()
        self.assertEqual(fetched["send_policy"], "full_auto")
        self.assertTrue(fetched["black_box_mode"])

    def test_settings_rejects_invalid_policy_and_extra_fields(self) -> None:
        account_id = self._create_account("alpha@example.com")
        invalid = self.client.patch(
            "/api/mcp/settings",
            headers=self._headers(account_id),
            json={"send_policy": "yolo"},
        )
        self.assertEqual(invalid.status_code, 422, invalid.text)
        extra = self.client.patch(
            "/api/mcp/settings",
            headers=self._headers(account_id),
            json={"send_policy": "stage_only", "unexpected": True},
        )
        self.assertEqual(extra.status_code, 422, extra.text)

    def test_workspace_draft_detail_loads_staged_draft(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        self._seed_contacts(account_id)
        with self._draft_patch(), self._retrieval_patch():
            staged = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={
                    "to": ["sam.park@vertex.ai"],
                    "instruction": "Say hello.",
                    "subject_hint": "Hello",
                },
            )
        draft_id = staged.json()["draft_id"]

        response = self.client.get(
            f"/api/draft/{draft_id}", headers=self._headers(account_id)
        )
        self.assertEqual(response.status_code, 200, response.text)
        # Local workspace endpoint (UI): returns the full draft for display.
        body = response.json()
        self.assertEqual(body["draft_id"], draft_id)
        self.assertEqual(body["status"], "PENDING_REVIEW")
        self.assertEqual(body["to"], ["sam.park@vertex.ai"])
        self.assertEqual(body["subject"], "Hello")
        self.assertIn("Draft body", body["body"])
        self.assertEqual(body["audience_type"], "1on1_private")
        self.assertIsInstance(body["resolution_meta"], dict)

    def test_audit_log_records_tool_lifecycle_without_content(self) -> None:
        account_id = self._create_account("alpha@example.com")
        self._seed_profile(account_id)
        self._seed_contacts(account_id)
        with self._draft_patch(), self._retrieval_patch():
            staged = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={
                    "to": ["sam.park@vertex.ai"],
                    "instruction": "Say hello.",
                    "subject_hint": "Confidential subject",
                },
            )
        draft_id = staged.json()["draft_id"]
        with self._revise_patch(), self._retrieval_patch():
            self.client.post(
                "/api/mcp/tweak-draft",
                headers=self._headers(account_id),
                json={"draft_id": draft_id, "instruction": "Shorten it."},
            )
        self.client.post(
            "/api/mcp/manage-draft",
            headers=self._headers(account_id),
            json={"action": "discard", "draft_id": draft_id},
        )

        response = self.client.get(
            "/api/mcp/audit?limit=30", headers=self._headers(account_id)
        )
        self.assertEqual(response.status_code, 200, response.text)
        entries = response.json()["entries"]
        self.assertEqual(response.json()["count"], len(entries))
        outcomes = [entry["outcome"] for entry in entries]
        self.assertIn("staged", outcomes)
        self.assertIn("tweaked", outcomes)
        self.assertIn("discarded", outcomes)
        self.assertEqual(entries[0]["outcome"], "discarded")
        rendered = json.dumps(entries)
        self.assertNotIn("Confidential subject", rendered)
        self.assertNotIn("Draft body", rendered)
        self.assertNotIn("Revised body", rendered)
        self.assertNotIn("sam.park@vertex.ai", rendered)

        bad_limit = self.client.get(
            "/api/mcp/audit?limit=0", headers=self._headers(account_id)
        )
        self.assertEqual(bad_limit.status_code, 422, bad_limit.text)


class McpServerHygieneTests(unittest.TestCase):
    """The stdio bridge must stay a thin, dependency-free HTTP client."""

    FORBIDDEN_IMPORTS = ("backend", "lancedb", "sqlite3", "sentence_transformers")

    @staticmethod
    def _module_path() -> Path:
        return REPO_ROOT / "mcp_server" / "proteus_mcp.py"

    def _imported_modules(self) -> set[str]:
        """Return every top-level module name imported by the bridge."""
        tree = ast.parse(self._module_path().read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.level:  # relative import inside the package
                    continue
                if node.module:
                    imported.add(node.module.split(".")[0])
        return imported

    def test_bridge_does_not_import_backend_or_heavy_dependencies(self) -> None:
        imported = self._imported_modules()
        for forbidden in self.FORBIDDEN_IMPORTS:
            self.assertNotIn(
                forbidden,
                imported,
                f"mcp_server/proteus_mcp.py must not import {forbidden}",
            )

    def test_bridge_imports_are_limited_to_the_http_client_and_sdk(self) -> None:
        imported = self._imported_modules()
        self.assertIn("httpx", imported)
        self.assertIn("mcp", imported)
        allowed = {"__future__", "logging", "os", "sys", "typing", "httpx", "mcp", "pydantic"}
        self.assertLessEqual(imported, allowed, f"unexpected imports: {imported - allowed}")

    def test_bridge_module_imports_cleanly(self) -> None:
        import mcp_server.proteus_mcp as bridge

        self.assertTrue(hasattr(bridge, "mcp"))
        for tool in (
            "proteus_draft_email",
            "proteus_draft_reply",
            "proteus_tweak_draft",
            "proteus_manage_draft",
            "proteus_send_draft",
        ):
            self.assertTrue(callable(getattr(bridge, tool)), tool)

    def test_bridge_exposes_exactly_five_tools(self) -> None:
        import asyncio

        import mcp_server.proteus_mcp as bridge

        tools = asyncio.run(bridge.mcp.list_tools())
        self.assertEqual(
            sorted(tool.name for tool in tools),
            [
                "proteus_draft_email",
                "proteus_draft_reply",
                "proteus_manage_draft",
                "proteus_send_draft",
                "proteus_tweak_draft",
            ],
        )

    def test_backend_offline_returns_friendly_error(self) -> None:
        import mcp_server.proteus_mcp as bridge

        with patch.object(bridge.httpx, "post", side_effect=bridge.httpx.ConnectError("offline")):
            result = bridge.proteus_draft_email(
                to=["sam@example.com"], instruction="Say hello."
            )

        self.assertIsInstance(result, dict)
        self.assertEqual(result["error"], "PROTEUS_OFFLINE")
        self.assertIn("Proteus backend is not running", result["message"])
        self.assertIn("Launch Proteus first.", result["message"])

    def test_bridge_sends_the_account_header(self) -> None:
        import mcp_server.proteus_mcp as bridge

        captured: dict[str, Any] = {}

        class _Response:
            status_code = 200

            @staticmethod
            def json() -> dict[str, Any]:
                return {"draft_id": "d1", "status": "PENDING_REVIEW"}

        def _fake_post(url: str, **kwargs: Any) -> _Response:
            captured["url"] = url
            captured.update(kwargs)
            return _Response()

        with patch.object(bridge.httpx, "post", side_effect=_fake_post):
            result = bridge.proteus_draft_email(
                to=["sam@example.com"],
                instruction="Say hello.",
                account_id="acct-123",
            )

        self.assertEqual(result["draft_id"], "d1")
        self.assertEqual(captured["url"], "http://127.0.0.1:8000/api/mcp/draft-email")
        self.assertEqual(captured["headers"], {"X-Account-ID": "acct-123"})

    def test_bridge_omits_the_account_header_when_not_given(self) -> None:
        import mcp_server.proteus_mcp as bridge

        captured: dict[str, Any] = {}

        class _Response:
            status_code = 200

            @staticmethod
            def json() -> dict[str, Any]:
                return {"healthy": True}

        def _fake_post(url: str, **kwargs: Any) -> _Response:
            captured.update(kwargs)
            return _Response()

        with patch.object(bridge.httpx, "post", side_effect=_fake_post):
            bridge.proteus_manage_draft(action="status")

        self.assertEqual(captured["headers"], {})

    def test_bridge_passes_backend_error_bodies_through(self) -> None:
        import mcp_server.proteus_mcp as bridge

        class _Response:
            status_code = 409

            @staticmethod
            def json() -> dict[str, Any]:
                return {
                    "error": "AMBIGUOUS_THREAD",
                    "match_count": 2,
                    "message": "Multiple threads matched; specify sender or topic more precisely.",
                }

        with patch.object(bridge.httpx, "post", return_value=_Response()):
            result = bridge.proteus_draft_reply(
                thread_query="sam", instruction="Say hello."
            )

        self.assertEqual(result["error"], "AMBIGUOUS_THREAD")
        self.assertEqual(result["match_count"], 2)

    def test_bridge_normalizes_unstructured_error_bodies(self) -> None:
        """An unexpected error shape still yields a stable error/message pair."""
        import mcp_server.proteus_mcp as bridge

        class _Response:
            status_code = 500

            @staticmethod
            def json() -> dict[str, Any]:
                return {"detail": "internal failure"}

        with patch.object(bridge.httpx, "post", return_value=_Response()):
            result = bridge.proteus_manage_draft(action="status")

        self.assertEqual(result["error"], "HTTP_500")
        self.assertEqual(result["message"], "internal failure")

        class _HtmlResponse:
            status_code = 502

            @staticmethod
            def json() -> dict[str, Any]:
                raise ValueError("not json")

        with patch.object(bridge.httpx, "post", return_value=_HtmlResponse()):
            result = bridge.proteus_manage_draft(action="status")

        self.assertEqual(result["error"], "HTTP_502")
        self.assertIn("could not complete", result["message"])

    def test_bridge_writes_nothing_to_stdout(self) -> None:
        import contextlib
        import io
        import mcp_server.proteus_mcp as bridge

        source = self._module_path().read_text(encoding="utf-8")
        # A stray print() would corrupt the MCP JSON-RPC framing on stdout.
        self.assertNotIn("print(", source)
        self.assertIn("sys.stderr", source)

        class _Response:
            status_code = 200

            @staticmethod
            def json() -> dict[str, Any]:
                return {"ok": True}

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with patch.object(bridge.httpx, "post", return_value=_Response()):
                bridge.proteus_draft_email(to=["a@example.com"], instruction="Hi.")
                bridge.proteus_draft_reply(thread_query="a", instruction="Hi.")
                bridge.proteus_tweak_draft(draft_id="d1", instruction="Shorter.")
                bridge.proteus_manage_draft(action="status")
                bridge.proteus_send_draft(draft_id="d1", confirm_send=False)
            with patch.object(
                bridge.httpx,
                "post",
                side_effect=bridge.httpx.ConnectError("down"),
            ):
                bridge.proteus_manage_draft(action="status")
        self.assertEqual(buf.getvalue(), "")

    def test_sdk_requires_literal_true_for_confirmation(self) -> None:
        import asyncio
        import mcp_server.proteus_mcp as bridge

        for value in ("true", 1, True):
            with self.subTest(value=value), patch.object(bridge, "_request", return_value={}) as post:
                try:
                    asyncio.run(bridge.mcp.call_tool(
                        "proteus_send_draft", {"draft_id": "d1", "confirm_send": value}
                    ))
                except Exception as exc:
                    self.assertEqual(type(exc).__name__, "ToolError")
                    self.assertIsNot(value, True)
                if post.called:
                    self.assertIs(post.call_args.args[1]["confirm_send"], value is True)
                elif value is True:
                    self.fail("explicit confirmation was lost")

    def test_bridge_send_draft_does_not_coerce_string_confirm_send(self) -> None:
        import mcp_server.proteus_mcp as bridge

        captured: dict[str, Any] = {}

        class _Response:
            status_code = 200

            @staticmethod
            def json() -> dict[str, Any]:
                return {"status": "CONFIRMATION_REQUIRED"}

        def _fake_post(url: str, **kwargs: Any) -> _Response:
            captured["url"] = url
            captured.update(kwargs)
            return _Response()

        with patch.object(bridge.httpx, "post", side_effect=_fake_post):
            bridge.proteus_send_draft(draft_id="d1", confirm_send="false")  # type: ignore[arg-type]

        self.assertEqual(captured["url"], "http://127.0.0.1:8000/api/mcp/send-draft")
        self.assertIs(captured["json"]["confirm_send"], False)

    def test_bridge_tweak_forwards_recipients_and_respects_api_url(self) -> None:
        import mcp_server.proteus_mcp as bridge

        captured: dict[str, Any] = {}

        class _Response:
            status_code = 200

            @staticmethod
            def json() -> dict[str, Any]:
                return {"draft_id": "d1", "status": "PENDING_REVIEW"}

        def _fake_post(url: str, **kwargs: Any) -> _Response:
            captured["url"] = url
            captured.update(kwargs)
            return _Response()

        with patch.dict(os.environ, {"PROTEUS_API_URL": "http://127.0.0.1:9999/"}), patch.object(
            bridge.httpx, "post", side_effect=_fake_post
        ):
            bridge.proteus_tweak_draft(
                draft_id="d1",
                instruction="Add Cc.",
                to=["a@example.com"],
                cc=["b@example.com"],
                bcc=[],
                account_id="  acct-1  ",
            )

        self.assertEqual(captured["url"], "http://127.0.0.1:9999/api/mcp/tweak-draft")
        self.assertEqual(captured["headers"], {"X-Account-ID": "acct-1"})
        self.assertEqual(
            captured["json"],
            {
                "draft_id": "d1",
                "instruction": "Add Cc.",
                "to": ["a@example.com"],
                "cc": ["b@example.com"],
                "bcc": [],
            },
        )

    def test_bridge_timeout_returns_proteus_timeout(self) -> None:
        import mcp_server.proteus_mcp as bridge

        with patch.object(
            bridge.httpx, "post", side_effect=bridge.httpx.ReadTimeout("timed out")
        ):
            result = bridge.proteus_draft_email(to=["a@example.com"], instruction="Hi.")

        self.assertEqual(result["error"], "PROTEUS_TIMEOUT")
        self.assertIn("timed out", result["message"])

    def test_bridge_normalizes_pydantic_422_list_detail(self) -> None:
        import mcp_server.proteus_mcp as bridge

        class _Response:
            status_code = 422

            @staticmethod
            def json() -> dict[str, Any]:
                return {"detail": [{"loc": ["body", "instruction"], "msg": "missing"}]}

        with patch.object(bridge.httpx, "post", return_value=_Response()):
            result = bridge.proteus_draft_email(to=["a@example.com"], instruction="")

        self.assertEqual(result["error"], "HTTP_422")
        self.assertIn("could not complete", result["message"])


class McpSanitizerUnitTests(unittest.TestCase):
    """Unit tests for the explainability sanitizer."""

    def test_sanitizer_drops_rule_text_and_snippets(self) -> None:
        from backend.mcp_bridge import _sanitize_explainability

        meta = {
            "audience_type": "group_cc",
            "recipient_rules_applied": 2,
            "recipient_rules_suppressed": 1,
            "examples_matched": 3,
            "cold_start_fallback": False,
            "explainability": {
                "audience_type": "group_cc",
                "confidence_level": "high",
                "retrieved_examples_count": 3,
                "recipient_rules_used": [LEARNED_RULE],
                "global_rules_used": [LEARNED_RULE],
                "suppressed_rules": [{"rule": LEARNED_RULE}],
                "retrieved_examples_summary": [SENT_BODY],
                "default_style_used": False,
            },
        }

        result = _sanitize_explainability(meta)

        self.assertEqual(result["audience_type"], "group_cc")
        self.assertEqual(result["confidence_level"], "high")
        self.assertEqual(result["retrieved_examples_count"], 3)
        self.assertEqual(result["recipient_rules_applied_count"], 2)
        self.assertEqual(result["suppressed_rules_count"], 1)
        self.assertFalse(result["default_style_used"])
        rendered = json.dumps(result)
        for secret in ALL_SECRETS:
            self.assertNotIn(secret, rendered)

    def test_sanitizer_is_total_for_empty_input(self) -> None:
        from backend.mcp_bridge import _sanitize_explainability

        result = _sanitize_explainability({})
        self.assertEqual(result["audience_type"], "1on1_private")
        self.assertEqual(result["confidence_level"], "low")
        self.assertEqual(result["retrieved_examples_count"], 0)

    def test_sanitizer_rejects_unknown_enum_values(self) -> None:
        from backend.mcp_bridge import _sanitize_explainability

        result = _sanitize_explainability(
            {"audience_type": "everyone", "confidence": {"level": "certain"}}
        )
        self.assertEqual(result["audience_type"], "1on1_private")
        self.assertEqual(result["confidence_level"], "low")

    def test_sanitizer_ignores_bool_and_negative_counts(self) -> None:
        from backend.mcp_bridge import _sanitize_explainability

        result = _sanitize_explainability(
            {
                "recipient_rules_applied": True,
                "recipient_rules_suppressed": -5,
                "explainability": {"retrieved_examples_count": "not-a-number"},
            }
        )
        self.assertEqual(result["recipient_rules_applied_count"], 0)
        self.assertEqual(result["suppressed_rules_count"], 0)
        self.assertEqual(result["retrieved_examples_count"], 0)

    def test_score_thread_ignores_repeated_query_tokens(self) -> None:
        from backend.mcp_bridge import _score_thread

        thread = {
            "latest_sender_name": "Sam Park",
            "latest_sender_email": "sam.park@vertex.ai",
            "subject": "Quarterly update",
        }
        self.assertEqual(_score_thread(["sam", "sam", "sam", "missing"], thread), 0.5)


class McpClientConfigTests(_McpTestBase, _LeakAssertions):
    """GET /api/mcp/client-config is read-only, account-free, and secret-free."""

    def test_client_config_returns_valid_json_and_skill(self) -> None:
        response = self.client.get("/api/mcp/client-config")
        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "client-config")
        body = response.json()
        self.assertEqual(
            set(body),
            {
                "command",
                "args",
                "env",
                "mcp_config_json",
                "skill_md_path",
                "skill_md_content",
            },
        )
        config = json.loads(body["mcp_config_json"])
        self.assertIn("mcpServers", config)
        self.assertIn("proteus", config["mcpServers"])
        server = config["mcpServers"]["proteus"]
        self.assertEqual(
            server["env"]["PROTEUS_API_URL"], "http://127.0.0.1:8000"
        )
        self.assertTrue(body["command"])
        self.assertTrue(body["args"])
        self.assertIn(
            body["args"], (["--mcp"], ["-m", "mcp_server.proteus_mcp"])
        )
        self.assertTrue(body["skill_md_content"].strip())
        for tool in (
            "proteus_draft_email",
            "proteus_draft_reply",
            "proteus_tweak_draft",
            "proteus_manage_draft",
            "proteus_send_draft",
        ):
            self.assertIn(tool, body["skill_md_content"])
        self.assertTrue(
            body["skill_md_path"].replace("\\", "/").endswith("mcp_server/SKILL.md")
        )
        lowered = body["mcp_config_json"].lower()
        for forbidden in ("authorization", "password", "refresh_token", "access_token"):
            self.assertNotIn(forbidden, lowered)
        for secret in ALL_SECRETS:
            self.assertNotIn(secret, body["mcp_config_json"])


class LauncherMcpEntrypointTests(unittest.TestCase):
    """launcher.py --mcp hands straight to proteus_mcp.main with clean stdout."""

    def test_mcp_flag_routes_to_proteus_mcp_main_with_clean_stdout(self) -> None:
        import contextlib
        import io
        import launcher

        calls = {"mcp_main": 0}

        def fake_mcp_main() -> None:
            calls["mcp_main"] += 1

        def forbid(name: str):
            def _raise(*args: Any, **kwargs: Any) -> None:
                raise AssertionError(f"{name} must not run in --mcp mode")
            return _raise

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with (
            patch.object(
                sys,
                "argv",
                ["Proteus.exe", "--mcp", "--api-url", "http://127.0.0.1:8123"],
            ),
            patch.dict(os.environ, {}, clear=False),
            patch("mcp_server.proteus_mcp.main", side_effect=fake_mcp_main),
            patch.object(launcher, "cleanup_stale_ports", forbid("cleanup_stale_ports")),
            patch.object(launcher, "setup_environment", forbid("setup_environment")),
            patch.object(launcher, "build_frontend", forbid("build_frontend")),
            patch.object(launcher, "ensure_ollama", forbid("ensure_ollama")),
            patch.object(launcher, "start_backend", forbid("start_backend")),
            patch.object(launcher, "open_browser", forbid("open_browser")),
            patch.object(launcher, "cleanup", forbid("cleanup")),
            contextlib.redirect_stdout(out_buf),
            contextlib.redirect_stderr(err_buf),
        ):
            exit_code = launcher.main()
            api_url = os.environ.get("PROTEUS_API_URL")

        self.assertEqual(exit_code, 0)
        self.assertEqual(calls["mcp_main"], 1)
        self.assertEqual(out_buf.getvalue(), "")
        self.assertEqual(api_url, "http://127.0.0.1:8123")

    def test_proteus_mcp_exposes_main_helper(self) -> None:
        import mcp_server.proteus_mcp as bridge

        self.assertTrue(callable(getattr(bridge, "main", None)))


class McpAuditEndpointTests(_McpTestBase, _LeakAssertions):
    """GET /api/mcp/audit returns recent, account-scoped, content-free rows."""

    def test_audit_returns_recent_entries_with_zero_email_content(self) -> None:
        account_id = self._create_account("alpha@example.com")
        other_id = self._create_account("beta@example.com")
        self._seed_profile(account_id)
        self._seed_contacts(account_id)

        with self._draft_patch(), self._retrieval_patch():
            draft = self.client.post(
                "/api/mcp/draft-email",
                headers=self._headers(account_id),
                json={
                    "to": ["sam.park@vertex.ai"],
                    "instruction": "Share the updated launch timeline.",
                    "subject_hint": "Confidential launch timeline",
                },
            )
        self.assertEqual(draft.status_code, 200, draft.text)

        response = self.client.get(
            "/api/mcp/audit?limit=10", headers=self._headers(account_id)
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assert_no_leak(response, "audit")
        body = response.json()
        self.assertGreaterEqual(body["count"], 1)
        entry = body["entries"][0]
        self.assertEqual(entry["tool_name"], "draft-email")
        self.assertEqual(entry["outcome"], "staged")
        self.assertEqual(entry["privacy_mode"], "standard")

        text = response.text
        for forbidden in (
            PRIVATE_SUBJECT,
            "Confidential launch timeline",
            "sam.park@vertex.ai",
            "alpha@example.com",
            "Hi Sam",
            SENT_BODY,
        ):
            self.assertNotIn(forbidden, text)

        other = self.client.get(
            "/api/mcp/audit?limit=10", headers=self._headers(other_id)
        )
        self.assertEqual(other.status_code, 200, other.text)
        self.assertEqual(other.json()["count"], 0)


if __name__ == "__main__":
    unittest.main()
