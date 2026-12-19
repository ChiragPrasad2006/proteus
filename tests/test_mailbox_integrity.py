"""Offline regressions for mailbox, sync and storage boundaries."""

import ssl
from unittest.mock import Mock, patch

import pytest

from backend.auth.microsoft_oauth import refresh_outlook_token
from backend.auth.zoho_oauth import refresh_zoho_token
from backend.config import Settings
from backend.connectors.base import ConnectorError
from backend.connectors.gmail_app_password import GmailAppPasswordConnector
from backend.connectors.imap_mbox import ImapConnector
from backend.connectors.zoho_connector import ZohoMailConnector
from backend.ingestion import initial_sync
from backend.storage import secret_vault
from backend.storage.profile_store import ProfileStore


def test_fernet_fallback_round_trip_and_isolation(tmp_path):
    with patch.object(secret_vault, "_dpapi_protect", side_effect=OSError):
        token = secret_vault.protect_secret("test-secret", tmp_path)
    assert secret_vault.reveal_secret(token, tmp_path) == "test-secret"
    with pytest.raises(ValueError):
        secret_vault.reveal_secret(token, tmp_path / "other")


def test_damaged_key_is_not_overwritten(tmp_path):
    path = tmp_path / "app_password.key"
    path.write_bytes(b"damaged")
    with pytest.raises((ValueError, RuntimeError)):
        secret_vault._protect_fernet("test", path)
    assert path.read_bytes() == b"damaged"


def test_gmail_sent_peek():
    with patch("imaplib.IMAP4_SSL") as transport:
        client = transport.return_value.__enter__.return_value
        client.select.return_value = ("OK", [])
        client.search.return_value = ("OK", [b"7"])
        client.fetch.return_value = ("NO", [])
        GmailAppPasswordConnector("test@example.org", "a" * 16).fetch_sent_emails()
        assert client.select.call_args.kwargs["readonly"]
        client.fetch.assert_called_once_with("7", "(BODY.PEEK[])")


@pytest.mark.parametrize("connector", [
    GmailAppPasswordConnector("test@example.org", "a" * 16),
    ZohoMailConnector("test@example.org", "test"),
    ZohoMailConnector("test@example.org", "test", smtp_port=587),
    ImapConnector("example.org", "test", "test"),
])
def test_mail_tls_verifies_peer(connector):
    with patch("imaplib.IMAP4_SSL") as imap, patch("smtplib.SMTP_SSL") as smtp, patch("smtplib.SMTP") as plain:
        connector.test_connection()
        contexts = [imap.call_args.kwargs.get("ssl_context")]
        if smtp.called:
            contexts.append(smtp.call_args.kwargs.get("context"))
        if plain.called:
            contexts.append(plain.return_value.__enter__.return_value.starttls.call_args.kwargs.get("context"))
        for context in contexts:
            assert context and context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED


@pytest.mark.parametrize("refresh", [refresh_outlook_token, refresh_zoho_token])
@pytest.mark.parametrize("response", [
    {"access_token": " "}, {"access_token": "valid", "expires_in": None}, {"refresh_token": "private"},
])
def test_bad_refresh_does_not_replace_or_disclose_credentials(refresh, response):
    with patch("httpx.post") as post:
        post.return_value.json.return_value = response
        with pytest.raises(ConnectorError) as error:
            refresh({"client_id": "id", "client_secret": "secret"}, "old")
        assert "private" not in str(error.value)


@pytest.mark.parametrize("refresh", [refresh_outlook_token, refresh_zoho_token])
def test_refresh_keeps_previous_token_when_rotation_blank(refresh):
    with patch("httpx.post") as post:
        post.return_value.json.return_value = {"access_token": "new", "refresh_token": " "}
        assert refresh({"client_id": "id", "client_secret": "secret"}, "old")["refresh_token"] == "old"


def test_sync_reentry_is_idempotent(tmp_path):
    settings = Settings(local_user_data_dir=tmp_path)
    manager = Mock()
    connector = Mock()
    connector.fetch_inbox_threads.return_value = []

    def fetch(limit):
        if connector.fetch_sent_emails.call_count == 1:
            initial_sync.start_initial_sync("account", settings, manager, background=False)
        return []

    connector.fetch_sent_emails.side_effect = fetch
    with patch.object(initial_sync, "get_connector_for_account", return_value=connector):
        state = initial_sync.start_initial_sync("account", settings, manager, background=False)
    assert state["initial_sync_completed"]
    connector.fetch_sent_emails.assert_called_once()


def test_mcp_partial_write_cannot_reenable_auto_send(tmp_path):
    settings = Settings(local_user_data_dir=tmp_path).for_account("account")
    first, second = ProfileStore(settings), ProfileStore(settings)
    stale = first.update_mcp_settings(send_policy="full_auto")
    second.update_mcp_settings(send_policy="stage_only")
    with patch.object(first, "get_mcp_settings", return_value=stale):
        first.update_mcp_settings(black_box_mode=True)
    assert second.get_mcp_settings()["send_policy"] == "stage_only"
    assert second.get_mcp_settings()["black_box_mode"]


@pytest.mark.skipif(secret_vault.sys.platform != "win32", reason="Windows DPAPI")
def test_dpapi_account_binding_and_legacy(tmp_path):
    root = tmp_path / "accounts"
    token = secret_vault.protect_secret("test", root / "one")
    assert token.startswith("dpapi:")
    assert secret_vault.reveal_secret(token, root / "one") == "test"
    with pytest.raises((OSError, ValueError)):
        secret_vault.reveal_secret(token, root / "two")
    legacy = secret_vault._dpapi_protect("old")
    assert secret_vault.reveal_secret(legacy, root / "one") == "old"
