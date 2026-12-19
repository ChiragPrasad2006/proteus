import json
from types import SimpleNamespace

import httpx
import pytest

from backend.profiler import qwen_profiler


@pytest.mark.parametrize("first_message", [{"content": "", "thinking": "Planning"}, None])
def test_ollama_profiler_retries_missing_final_answer(monkeypatch, first_message):
    sample = [SimpleNamespace(recipient_domain="example.test", clean_body="Quick question. Please answer.", signature="")]
    profiler = qwen_profiler.QwenStyleProfiler(
        SimpleNamespace(ollama_url="http://localhost:11434", ollama_num_ctx=8192)
    )
    style = {
        "formality": "casual",
        "tone": "uses a brief question and asks for an answer",
        "directness": "high",
        "vocabulary_level": "simple",
        "sentence_structure": "short & punchy",
        "formatting_preferences": [],
        "characteristic_phrases": [],
    }
    replies = iter([first_message, {"content": json.dumps(style)}])
    requests = []

    def post(url, *, json, timeout):
        requests.append(json)
        return httpx.Response(200, json={"message": next(replies)}, request=httpx.Request("POST", url))

    monkeypatch.setattr(qwen_profiler.httpx, "post", post)

    card = profiler._profile_with_ollama(sample, "qwen3.5:9b")

    assert card.tone == style["tone"]
    assert card.source == "ollama"
    assert card.sampled_email_count == 1
    assert len(requests) == 2
    for request in requests:
        assert request["think"] is False
        assert "think" not in request["options"]
        assert request["format"] == qwen_profiler.LOCAL_STYLE_CARD_SCHEMA
    assert requests[0]["messages"] != requests[1]["messages"]
    assert all(message["role"] != "assistant" for message in requests[1]["messages"])


def test_calibration_persists_a_stylometry_profile_when_local_models_fail(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from backend.config import Settings
    from backend.main import create_app
    from backend.schemas import CleanedSentEmail
    from backend.storage.profile_store import ProfileStore

    settings = Settings(
        local_user_data_dir=tmp_path,
        lancedb_dir=tmp_path / "lancedb",
        exported_model_dir=tmp_path / "no-model",
        model_name="qwen3.5:9b",
        ollama_fallback_model="qwen3.5:9b",
        profiler_mode="local",
    )
    body = "Hi Sam,\n\nPlease review the latest notes before we meet."
    ProfileStore(settings).save_cleaned_emails(
        [CleanedSentEmail(message_id="1", raw_body=body, clean_body=body, word_count=11)]
    )

    def post(url, *, json, timeout):
        return httpx.Response(
            200, json={"message": {"content": ""}}, request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(qwen_profiler.httpx, "post", post)
    client = TestClient(create_app(settings))

    response = client.post("/api/onboarding/build-profile")

    assert response.status_code == 200
    profile = response.json()
    assert profile["global_style_card"]["source"] == "heuristic"
    assert profile["global_style_card"]["sampled_email_count"] == 1
    assert client.get("/api/profile").json() == profile
