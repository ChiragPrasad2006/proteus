"""Offline mailbox consent through the real OAuth URL builder and callback routes."""
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import requests
from fastapi.testclient import TestClient

from backend import main
from backend.config import Settings
from backend.connectors.factory import get_connector_for_account
from backend.connectors.gmail_connector import GMAIL_ALL_SCOPES, GmailConnector

EMAIL = "owner@example.org"
PROVIDERS = ("google", "outlook", "zoho")


@pytest.fixture
def login(tmp_path, monkeypatch):
    settings = Settings(local_user_data_dir=tmp_path, profiler_mode="heuristic")
    client = TestClient(main.create_app(settings=settings), follow_redirects=False)
    account = client.post("/api/auth/identity", json={"email": EMAIL, "display_name": "Owner"}).json()["account"]
    assert not account["mailbox_connected"]
    web = dict(client_id="id", client_secret="secret", redirect_uris=[settings.google_oauth_redirect_uri],
               auth_uri="https://accounts.google.com/o/oauth2/auth", token_uri="https://oauth2.googleapis.com/token")
    assert client.post("/api/auth/google/upload-credentials", json={"client_secret_json": json.dumps({"web": web})}).is_success
    monkeypatch.setattr(main, "start_initial_sync", lambda *a: None)
    monkeypatch.setattr(main, "load_outlook_oauth_config", lambda *_: dict(client_id="id", tenant_id="common"))
    monkeypatch.setattr(main, "load_zoho_oauth_config", lambda *_: dict(client_id="id", region="in"))
    return client, account["account_id"], settings


def begin(login, provider):
    client, aid, _ = login
    return client.post(f"/api/auth/{provider}/start", params={"account_id": aid}).json()


def callback(client, provider, state):
    res = client.get(f"/api/auth/{provider}/callback", params={"code": "offline", "state": state})
    return res.headers["location"]


def mock_provider(monkeypatch, email=EMAIL, scopes=GMAIL_ALL_SCOPES):
    def token(self, request, **kwargs):
        assert request.url == "https://oauth2.googleapis.com/token"
        assert "code_verifier=" in request.body
        response = requests.Response()
        response.request = request
        response.status_code = 200
        response._content = json.dumps(dict(access_token="offline-access", refresh_token="offline-refresh",
                                            expires_in=3600, token_type="Bearer", scope=" ".join(scopes))).encode()
        return response

    monkeypatch.setattr(requests.Session, "send", token)
    monkeypatch.setattr(httpx, "get", lambda url, **kw: httpx.Response(200, json={"email": email}, request=httpx.Request("GET", url)))
    for provider in ("outlook", "zoho"):
        monkeypatch.setattr(main, f"exchange_{provider}_code", lambda *a, **kw: {"access_token": "offline"})
    monkeypatch.setattr(main, "fetch_microsoft_user_info", lambda *a: {"mail": email})
    monkeypatch.setattr(main, "fetch_zoho_user_info", lambda *a, **kw: {"email": email, "zoho_account_id": "1"})


@pytest.mark.parametrize("provider", PROVIDERS)
def test_mailbox_unlock(login, monkeypatch, provider):
    client, aid, settings = login
    mock_provider(monkeypatch)
    start = begin(login, provider)
    if provider == "google":
        query = parse_qs(urlsplit(start["auth_url"]).query)
        assert query["redirect_uri"] == ["http://127.0.0.1:8000/api/auth/google/callback"]
        assert set(query["scope"][0].split()) == set(GMAIL_ALL_SCOPES)
        assert query["code_challenge_method"] == ["S256"]
    assert callback(client, provider, start["state"]).endswith(f"/workspace?auth=success&account_id={aid}")
    data = client.get("/api/accounts").json()
    assert data["active_account_id"] == aid
    only, = data["accounts"]
    assert only["account_id"] == aid and only["mailbox_connected"]
    if provider == "google":
        for purpose in ("inbox", "send"):
            conn = get_connector_for_account(aid, settings, purpose=purpose)
            assert conn._get_credentials(require_send=purpose == "send").token == "offline-access"
            assert "offline-refresh" not in conn.token_file.read_text()
    assert "unknown_or_expired_state" in callback(client, provider, start["state"])


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("failure", ["expired", "wrong_email", "storage"])
def test_failed_unlock(login, monkeypatch, provider, failure):
    client, aid, _ = login
    mock_provider(monkeypatch, "other@example.org" if failure == "wrong_email" else EMAIL)
    state = begin(login, provider)["state"]
    if failure == "expired":
        client.app.state.oauth_flows[state]["created_at"] -= 901
    if failure == "storage":
        def fail(*args):
            raise OSError("offline")
        if provider == "google":
            monkeypatch.setattr(GmailConnector, "save_credentials", fail)
        else:
            monkeypatch.setattr(main, f"save_{provider}_tokens", fail)
    assert "/workspace?auth=error" in callback(client, provider, state)
    data = client.get("/api/accounts").json()
    assert data["active_account_id"] == aid and len(data["accounts"]) == 1
    assert not data["accounts"][0]["mailbox_connected"]


def test_partial_consent(login, monkeypatch):
    mock_provider(monkeypatch, scopes=GMAIL_ALL_SCOPES[:-1])
    client = login[0]
    assert "/workspace?auth=error" in callback(client, "google", begin(login, "google")["state"])
    assert not client.get("/api/accounts").json()["accounts"][0]["mailbox_connected"]


def test_wrong_provider(login):
    state = begin(login, "zoho")["state"]
    assert "unknown_or_expired_state" in callback(login[0], "google", state)


def test_invalid_redirect(login):
    body = {"web": {"redirect_uris": ["http://localhost:9999"]}}
    assert login[0].post("/api/auth/google/upload-credentials", json={"client_secret_json": json.dumps(body)}).status_code == 400



def test_upload_protects_client_secret(login):
    path = login[2].local_user_data_dir / "client_secret.json"
    assert '"client_secret": "secret"' not in path.read_text()
    assert begin(login, "google")["state"]


def test_identity_sign_in_preserves_connected_provider(login, monkeypatch):
    client, aid, _ = login
    mock_provider(monkeypatch)
    assert "auth=success" in callback(client, "outlook", begin(login, "outlook")["state"])
    account = client.post("/api/auth/identity", json={"email": EMAIL, "display_name": "Owner"}).json()["account"]
    assert account["account_id"] == aid and account["provider"] == "outlook"


def test_malformed_google_client(login):
    client, _, settings = login
    settings.local_user_data_dir.joinpath("client_secret.json").write_text("bad")
    assert client.post("/api/auth/google/start").status_code == 400


def test_google_identity_only(login, monkeypatch):
    client, aid, _ = login
    mock_provider(monkeypatch, scopes=GMAIL_ALL_SCOPES[:-2])
    start = client.post("/api/auth/google/start").json()
    query = parse_qs(urlsplit(start["auth_url"]).query)
    assert set(query["scope"][0].split()) == set(GMAIL_ALL_SCOPES[:-2])
    assert callback(client, "google", start["state"]).endswith(f"/workspace?auth=success&account_id={aid}")
    assert not client.get("/api/accounts").json()["accounts"][0]["mailbox_connected"]


def test_zoho_password_storage_failure_stays_locked(login, monkeypatch):
    from unittest.mock import Mock
    client, aid, _ = login
    fake = Mock()
    fake.test_connection.return_value = {}
    fake.fetch_sent_emails.return_value = []
    monkeypatch.setattr(main, "ZohoMailConnector", lambda **kwargs: fake)
    monkeypatch.setattr(main, "protect_secret", Mock(side_effect=OSError("private")))
    client = TestClient(client.app, raise_server_exceptions=False)
    response = client.post("/api/onboarding/connect-zoho", headers={"X-Account-ID": aid},
                           json={"email": EMAIL, "app_password": "offline-password", "region": "in"})
    assert response.status_code == 500
    assert not client.get("/api/accounts").json()["accounts"][0]["mailbox_connected"]
    assert "private" not in response.text


@pytest.mark.parametrize("provider", ["gmail", "zoho"])
def test_storage_failure_precedes_profile_creation(login, monkeypatch, provider):
    from unittest.mock import Mock
    client, aid, _ = login
    fake = Mock()
    fake.test_connection.return_value = {}
    fake.fetch_sent_emails.return_value = []
    monkeypatch.setattr(main, "ZohoMailConnector", Mock(return_value=fake))
    monkeypatch.setattr(main, "GmailAppPasswordConnector", Mock(return_value=fake))
    ingest = Mock()
    monkeypatch.setattr(main, "_clean_and_persist", ingest)
    monkeypatch.setattr(main, "protect_secret", Mock(side_effect=OSError("private")))
    route, body = "connect-app-password", {"app_password": "a" * 16}
    if provider == "zoho":
        route = "connect-zoho"
        body.update(email=EMAIL, region="in")
    response = TestClient(client.app, raise_server_exceptions=False).post(
        "/api/onboarding/" + route, headers={"X-Account-ID": aid}, json=body)
    assert response.status_code == 500
    ingest.assert_not_called()
    assert not client.get("/api/accounts").json()["accounts"][0]["mailbox_connected"]
