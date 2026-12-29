import base64
import json

import httpx
import pytest
import respx

from backend import transcribe
from backend.config import OPENROUTER_API_URL

AUDIO = b"RIFF" + b"\x00" * 4000


@pytest.fixture(autouse=True)
def fresh_model_cache(monkeypatch):
    monkeypatch.setattr(transcribe, "_model_cache", {"id": None, "at": 0.0})
    monkeypatch.setattr(transcribe, "get_api_key", lambda provider: "test-key" if provider == "openrouter" else None)


def test_decode_audio_rejects_bad_input():
    with pytest.raises(transcribe.TranscriptionError) as exc:
        transcribe.decode_audio("")
    assert exc.value.code == "no_audio"

    with pytest.raises(transcribe.TranscriptionError) as exc:
        transcribe.decode_audio("not base64!!")
    assert exc.value.code == "invalid_audio"

    with pytest.raises(transcribe.TranscriptionError) as exc:
        transcribe.decode_audio(base64.b64encode(b"tiny").decode())
    assert exc.value.code == "too_short"

    assert transcribe.decode_audio(base64.b64encode(AUDIO).decode()) == AUDIO


def test_pick_flash_model_prefers_newest_plain_flash_with_audio():
    models = [
        {"id": "google/gemini-3.5-flash", "created": 100, "architecture": {"input_modalities": ["text", "audio"]}},
        {"id": "google/gemini-3.8-flash", "created": 300, "architecture": {"input_modalities": ["text", "audio"]}},
        {"id": "google/gemini-3.8-flash:batch", "created": 300, "architecture": {"input_modalities": ["audio"]}},
        {"id": "google/gemini-3.9-flash-lite", "created": 400, "architecture": {"input_modalities": ["audio"]}},
        {"id": "google/gemini-4.0-flash", "created": 500, "architecture": {"input_modalities": ["text"]}},
    ]
    assert transcribe._pick_flash_model(models) == "google/gemini-3.8-flash"
    assert transcribe._pick_flash_model([]) is None


@respx.mock
async def test_transcribe_sends_audio_to_discovered_model():
    respx.get(transcribe.OPENROUTER_MODELS_URL).mock(return_value=httpx.Response(200, json={"data": [
        {"id": "google/gemini-3.8-flash", "created": 1, "architecture": {"input_modalities": ["audio"]}},
    ]}))
    chat = respx.post(OPENROUTER_API_URL).mock(return_value=httpx.Response(200, json={
        "choices": [{"message": {"content": "  שלום עולם  "}}],
        "usage": {"total_tokens": 10},
    }))

    result = await transcribe.transcribe_audio(AUDIO, "wav", "he")

    assert result["text"] == "שלום עולם"
    assert result["model"] == "google/gemini-3.8-flash"
    body = json.loads(chat.calls.last.request.content)
    assert body["model"] == "google/gemini-3.8-flash"
    parts = body["messages"][0]["content"]
    assert "Hebrew" in parts[0]["text"]
    assert parts[1]["input_audio"] == {"data": base64.b64encode(AUDIO).decode(), "format": "wav"}


@respx.mock
async def test_transcribe_falls_back_when_model_list_fails_and_reports_errors():
    respx.get(transcribe.OPENROUTER_MODELS_URL).mock(return_value=httpx.Response(500))
    chat = respx.post(OPENROUTER_API_URL).mock(return_value=httpx.Response(
        400, json={"error": {"message": "model not found"}}
    ))

    with pytest.raises(transcribe.TranscriptionError) as exc:
        await transcribe.transcribe_audio(AUDIO)

    assert exc.value.code == "failed"
    assert json.loads(chat.calls.last.request.content)["model"] == transcribe.FALLBACK_MODEL
    # A failed call clears the cached model so the next one looks it up again.
    assert transcribe._model_cache["id"] is None


async def test_transcribe_without_key(monkeypatch):
    monkeypatch.setattr(transcribe, "get_api_key", lambda provider: None)
    with pytest.raises(transcribe.TranscriptionError) as exc:
        await transcribe.transcribe_audio(AUDIO)
    assert exc.value.code == "needs_key"
