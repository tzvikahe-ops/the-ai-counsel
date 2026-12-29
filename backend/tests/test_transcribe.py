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
    monkeypatch.setattr(transcribe, "_model_cache", {"flash": None, "lite": None, "at": 0.0})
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


def test_pick_model_prefers_newest_match_with_audio():
    models = [
        {"id": "google/gemini-3.5-flash", "created": 100, "architecture": {"input_modalities": ["text", "audio"]}},
        {"id": "google/gemini-3.8-flash", "created": 300, "architecture": {"input_modalities": ["text", "audio"]}},
        {"id": "google/gemini-3.8-flash:batch", "created": 300, "architecture": {"input_modalities": ["audio"]}},
        {"id": "google/gemini-3.9-flash-lite", "created": 400, "architecture": {"input_modalities": ["audio"]}},
        {"id": "google/gemini-4.0-flash", "created": 500, "architecture": {"input_modalities": ["text"]}},
    ]
    assert transcribe._pick_model(models, transcribe._FLASH_MODEL_RE) == "google/gemini-3.8-flash"
    assert transcribe._pick_model(models, transcribe._FLASH_LITE_MODEL_RE) == "google/gemini-3.9-flash-lite"
    assert transcribe._pick_model([], transcribe._FLASH_MODEL_RE) is None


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
    assert transcribe._model_cache["flash"] is None


async def test_transcribe_without_key(monkeypatch):
    monkeypatch.setattr(transcribe, "get_api_key", lambda provider: None)
    with pytest.raises(transcribe.TranscriptionError) as exc:
        await transcribe.transcribe_audio(AUDIO)
    assert exc.value.code == "needs_key"


@respx.mock
async def test_partial_uses_flash_lite_and_falls_back_to_flash():
    respx.get(transcribe.OPENROUTER_MODELS_URL).mock(return_value=httpx.Response(200, json={"data": [
        {"id": "google/gemini-3.8-flash", "created": 2, "architecture": {"input_modalities": ["audio"]}},
        {"id": "google/gemini-3.5-flash-lite", "created": 1, "architecture": {"input_modalities": ["audio"]}},
    ]}))
    chat = respx.post(OPENROUTER_API_URL).mock(return_value=httpx.Response(200, json={
        "choices": [{"message": {"content": "draft"}}],
    }))

    result = await transcribe.transcribe_audio(AUDIO, partial=True)
    assert result["model"] == "google/gemini-3.5-flash-lite"
    final = await transcribe.transcribe_audio(AUDIO)
    assert final["model"] == "google/gemini-3.8-flash"
    assert chat.call_count == 2

    # No Flash Lite listed: partials use the Flash model too.
    transcribe._model_cache.update(flash=None, lite=None, at=0.0)
    respx.get(transcribe.OPENROUTER_MODELS_URL).mock(return_value=httpx.Response(200, json={"data": [
        {"id": "google/gemini-3.8-flash", "created": 2, "architecture": {"input_modalities": ["audio"]}},
    ]}))
    result = await transcribe.transcribe_audio(AUDIO, partial=True)
    assert result["model"] == "google/gemini-3.8-flash"


async def test_local_engine_is_used_when_ready(monkeypatch):
    from backend import local_whisper

    calls = []

    async def fake_local(data, language, partial):
        calls.append((language, partial))
        return "טקסט מקומי"

    monkeypatch.setattr(local_whisper, "is_installed", lambda: True)
    monkeypatch.setattr(local_whisper, "transcribe", fake_local)
    result = await transcribe.transcribe_audio(AUDIO, "webm", "he", partial=True)
    assert result["text"] == "טקסט מקומי"
    assert result["engine"] == "local"
    assert calls == [("he", True)]


@respx.mock
async def test_cloud_fallback_while_local_model_loads(monkeypatch):
    from backend import local_whisper

    async def not_ready(data, language, partial):
        return None

    monkeypatch.setattr(local_whisper, "is_installed", lambda: True)
    monkeypatch.setattr(local_whisper, "transcribe", not_ready)
    monkeypatch.setattr(transcribe, "_to_wav", lambda audio: b"WAVDATA" * 200)
    respx.get(transcribe.OPENROUTER_MODELS_URL).mock(return_value=httpx.Response(200, json={"data": []}))
    chat = respx.post(OPENROUTER_API_URL).mock(return_value=httpx.Response(200, json={
        "choices": [{"message": {"content": "from the cloud"}}],
    }))

    result = await transcribe.transcribe_audio(AUDIO, "webm", "he")

    assert result["engine"] == "cloud"
    sent = json.loads(chat.calls.last.request.content)["messages"][0]["content"][1]["input_audio"]
    assert sent["format"] == "wav"
    assert base64.b64decode(sent["data"]) == b"WAVDATA" * 200


async def test_compressed_audio_needs_local_engine(monkeypatch):
    from backend import local_whisper

    monkeypatch.setattr(local_whisper, "is_installed", lambda: False)
    with pytest.raises(transcribe.TranscriptionError) as exc:
        await transcribe.transcribe_audio(AUDIO, "webm", "he")
    assert exc.value.code == "invalid_audio"
    assert transcribe.engine_status() == {"local": False, "local_languages": [], "accepts_compressed": False}
