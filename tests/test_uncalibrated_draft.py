"""Exercise chat, persistence, editing and approval without a live model or mail transport."""
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from backend import main
from backend.config import Settings
from backend.schemas import SendReceipt
from backend.storage import ProfileStore


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    settings = Settings(local_user_data_dir=tmp_path, profiler_mode="heuristic")
    monkeypatch.setattr(main.LocalEmbedder, "load", Mock(side_effect=RuntimeError("offline")))
    monkeypatch.setattr(main.LanceDBVectorStore, "upsert_sent_email", Mock())
    app = main.create_app(settings)
    account = app.state.account_manager.create_account("sender@example.org", "Sam", mailbox_connected=True)
    client = TestClient(app, headers={"X-Account-ID": account.account_id})
    store = ProfileStore(settings.for_account(account.account_id))
    transport = Mock()
    transport.send_email.return_value = SendReceipt(status="sent", message_id="offline")
    monkeypatch.setattr(main, "get_connector_for_account", Mock(return_value=transport))
    monkeypatch.setattr(main, "_parse_chat_intent", Mock(return_value=dict(
        action="send", to_names=["lee@example.org"], cc_names=[], bcc_names=[], subject_hint="Hackathon",
        intent_bullets="Please prepare for the hackathon on December 25.", source="ollama")))
    monkeypatch.setattr(main.QwenDrafter, "generate_draft", Mock(return_value="Hi Lee, please prepare for December 25."))
    return client, store, transport


def turn(client):
    response = client.post("/api/chat/turn", json={
        "user_message": "Email lee@example.org about preparing for the hackathon on December 25.",
        "auto_send": True,
    })
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "PENDING_REVIEW", response.text
    return response.json()["draft_card"]


def test_no_profile_draft_can_be_refined_and_approved(workspace, monkeypatch):
    client, store, transport = workspace
    card = turn(client)
    assert "December 25" in card["body"]
    assert store.load_pending_draft(card["draft_id"])["draft"] == card["body"]
    transport.send_email.assert_not_called()
    monkeypatch.setattr(main.QwenDrafter, "revise_email_draft", Mock(return_value={
        "subject": "Hackathon", "body": "Please get ready for the hackathon on December 25."}))
    revised = client.post("/api/draft/tweak", json={"draft_id": card["draft_id"], "tweak_instruction": "Shorter"})
    assert revised.is_success, revised.text
    pending = store.load_pending_draft(card["draft_id"])
    assert pending["draft"].startswith("Please get ready")
    payload = dict(draft_id=card["draft_id"], final_subject="Hackathon", final_body=pending["draft"])
    result = client.post("/api/email/approve-and-learn", json=payload)
    assert result.json()["status"] == "SENT", result.text
    assert transport.send_email.call_count == 1
    assert store.load_pending_draft(card["draft_id"]) is None
    assert store.load_profile() is None


@pytest.mark.parametrize("reply", ["  ", main.DrafterUnavailable("offline")])
def test_empty_or_unavailable_model_still_stages_review(workspace, monkeypatch, reply):
    client, store, transport = workspace
    monkeypatch.setattr(main.QwenDrafter, "generate_draft", Mock(side_effect=[reply]))
    card = turn(client)
    assert "hackathon" in card["body"]
    assert store.load_pending_draft(card["draft_id"])["draft"] == card["body"]
    transport.send_email.assert_not_called()
    assert client.delete("/api/draft/" + card["draft_id"]).is_success


def test_failed_auto_send_is_staged_for_review(workspace):
    client, store, transport = workspace
    assert client.post("/api/onboarding/demo-seed").is_success
    demo = next(a for a in client.get("/api/accounts").json()["accounts"] if a["email"] == "chirag@expano.in")
    client.headers["X-Account-ID"] = demo["account_id"]
    assert client.post("/api/onboarding/build-profile").is_success
    store = ProfileStore(client.app.state.settings.for_account(demo["account_id"]))
    store.increment_recipient_sent_count("lee@example.org")
    transport.send_email.return_value = SendReceipt(status="failed", message_id="", error="offline")
    card = turn(client)
    assert transport.send_email.call_count == 1
    assert card["draft_id"] and store.load_pending_draft(card["draft_id"])["draft"] == card["body"]


def test_empty_revision_keeps_prior_draft(workspace, monkeypatch):
    client, store, _ = workspace
    card = turn(client)
    monkeypatch.setattr(main.QwenDrafter, "revise_email_draft", Mock(return_value={"subject": "Oops", "body": "  "}))
    result = client.post("/api/draft/tweak", json={"draft_id": card["draft_id"], "tweak_instruction": "Shorter"})
    assert result.status_code == 503
    assert store.load_pending_draft(card["draft_id"])["draft"] == card["body"]


def test_indexing_failure_after_delivery_never_offers_second_send(workspace, monkeypatch):
    client, store, transport = workspace
    card = turn(client)
    monkeypatch.setattr(main.LocalEmbedder, "load", Mock())
    monkeypatch.setattr(main.LanceDBVectorStore, "upsert_sent_email", Mock(side_effect=OSError("offline")))
    payload = dict(draft_id=card["draft_id"], final_subject=card["subject"], final_body=card["body"])
    result = client.post("/api/email/approve-and-learn", json=payload)
    assert result.json()["status"] == "SENT"
    assert store.load_pending_draft(card["draft_id"]) is None
    assert client.post("/api/email/approve-and-learn", json=payload).json()["status"] == "FAILED"
    assert transport.send_email.call_count == 1
