"""Speech-to-text for the chat composer's voice input.

The browser records the user, converts the recording to 16 kHz mono WAV and
posts it here as base64. We transcribe it with an audio-capable Gemini Flash
model through OpenRouter, so no extra API key is needed beyond the one most
installs already have.

While the user is still talking, the browser also sends the growing recording
as "partial" requests so text appears on screen as they speak. Partials use
the faster Flash Lite model; the final request on stop uses Flash.

When the optional local Whisper engine is installed (see local_whisper.py),
Hebrew recordings are transcribed on this machine instead, which is several
times faster; the cloud path above is the fallback while it loads or fails.
"""

import base64
import binascii
import logging
import re
import time
from typing import Optional

import httpx

from . import local_whisper
from .config import OPENROUTER_API_URL
from .credentials import get_api_key

logger = logging.getLogger(__name__)

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
# Used when the model list can't be fetched or has no plain Flash model.
FALLBACK_MODEL = "~google/gemini-flash-latest"
# 16 kHz mono 16-bit PCM is 32 KB/s, so this is roughly 7.5 minutes.
MAX_AUDIO_BYTES = 15 * 1024 * 1024
TRANSCRIBE_TIMEOUT = 120.0

_FLASH_MODEL_RE = re.compile(r"^google/gemini-[\d.]+-flash$")
_FLASH_LITE_MODEL_RE = re.compile(r"^google/gemini-[\d.]+-flash-lite$")
_MODEL_CACHE_TTL = 12 * 3600
_model_cache: dict = {"flash": None, "lite": None, "at": 0.0}

_LANGUAGE_NAMES = {"he": "Hebrew", "en": "English"}

_PROMPT = (
    "Transcribe this voice recording word for word. The speaker is most likely "
    "speaking {language}. Write it in the language actually spoken, with normal "
    "punctuation. Do not translate, summarize, answer or comment on it. Return "
    "only the transcript text. If there is no intelligible speech, return an "
    "empty response."
)


class TranscriptionError(Exception):
    """A user-facing transcription failure with the HTTP status to return."""

    def __init__(self, message: str, status_code: int = 502, code: str = "failed"):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def decode_audio(audio_base64: str) -> bytes:
    if not audio_base64:
        raise TranscriptionError("No audio received.", 400, "no_audio")
    if len(audio_base64) > MAX_AUDIO_BYTES * 4 // 3 + 4:
        raise TranscriptionError("Recording is too long.", 413, "too_long")
    try:
        data = base64.b64decode(audio_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise TranscriptionError("Audio is not valid base64.", 400, "invalid_audio") from exc
    if len(data) < 500:
        raise TranscriptionError("Recording is too short.", 400, "too_short")
    return data


def _pick_model(models: list, pattern: re.Pattern) -> Optional[str]:
    """Newest model whose id matches `pattern` and that accepts audio."""
    candidates = [
        m for m in models
        if pattern.match(m.get("id", ""))
        and "audio" in (m.get("architecture") or {}).get("input_modalities", [])
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda m: m.get("created") or 0)["id"]


async def _resolve_model(client: httpx.AsyncClient, api_key: str, partial: bool) -> str:
    kind = "lite" if partial else "flash"
    now = time.time()
    if _model_cache[kind] and now - _model_cache["at"] < _MODEL_CACHE_TTL:
        return _model_cache[kind]
    models: list = []
    try:
        response = await client.get(
            OPENROUTER_MODELS_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=15.0,
        )
        if response.status_code == 200:
            models = response.json().get("data", [])
    except Exception:
        logger.warning("Could not fetch OpenRouter models for transcription", exc_info=True)
    flash = _pick_model(models, _FLASH_MODEL_RE) or FALLBACK_MODEL
    lite = _pick_model(models, _FLASH_LITE_MODEL_RE) or flash
    _model_cache.update(flash=flash, lite=lite, at=now)
    return _model_cache[kind]


def engine_status() -> dict:
    """What the browser needs to know before it records. Opening the chat
    screen calls this, which also starts loading the local model."""
    local = local_whisper.is_installed()
    if local:
        local_whisper.preload_in_background()
    return {
        "local": local,
        "local_languages": sorted(local_whisper.SUPPORTED_LANGUAGES) if local else [],
        # The browser may send its own compressed recording (webm/mp4/ogg)
        # only when the server can decode it (PyAV comes with the local engine).
        "accepts_compressed": local,
        **({"local_status": local_whisper.status()} if local else {}),
    }


def _to_wav(audio: bytes) -> bytes:
    """Re-encode a compressed browser recording as 16 kHz mono WAV for the cloud."""
    import io
    import wave

    try:
        samples = local_whisper._decode_audio(audio)
    except Exception as exc:
        raise TranscriptionError("Could not read the recording.", 400, "invalid_audio") from exc
    pcm = (samples.clip(-1.0, 1.0) * 32767).astype("<i2").tobytes()
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(local_whisper.SAMPLE_RATE)
        wav.writeframes(pcm)
    return out.getvalue()


async def transcribe_audio(
    audio: bytes, audio_format: str = "wav", language: str = "he", partial: bool = False
) -> dict:
    if local_whisper.is_installed() and language in local_whisper.SUPPORTED_LANGUAGES:
        try:
            text = await local_whisper.transcribe(audio, language, partial)
        except Exception:
            logger.warning("Local transcription failed; using the cloud", exc_info=True)
            text = None
        if text is not None:
            return {"text": text, "model": f"local:{local_whisper.status()['model']}", "engine": "local"}

    if audio_format != "wav":
        if not local_whisper.is_installed():
            raise TranscriptionError("This audio format needs the local voice engine.", 400, "invalid_audio")
        audio = _to_wav(audio)
        audio_format = "wav"

    api_key = get_api_key("openrouter")
    if not api_key:
        raise TranscriptionError("Voice input needs an OpenRouter API key.", 400, "needs_key")

    prompt = _PROMPT.format(language=_LANGUAGE_NAMES.get(language, "Hebrew"))
    async with httpx.AsyncClient(timeout=TRANSCRIBE_TIMEOUT) as client:
        model = await _resolve_model(client, api_key, partial)
        payload = {
            "model": model,
            "temperature": 0,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "input_audio",
                        "input_audio": {
                            "data": base64.b64encode(audio).decode("ascii"),
                            "format": audio_format,
                        },
                    },
                ],
            }],
        }
        try:
            response = await client.post(
                OPENROUTER_API_URL,
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
            )
        except httpx.TimeoutException as exc:
            raise TranscriptionError("Transcription timed out.", 504, "timeout") from exc
        except httpx.HTTPError as exc:
            raise TranscriptionError("Could not reach the transcription service.", 502, "unreachable") from exc

    if response.status_code != 200:
        # The cached model may have been retired; pick again next time.
        _model_cache.update(flash=None, lite=None, at=0.0)
        detail = ""
        try:
            detail = response.json().get("error", {}).get("message", "")
        except Exception:
            pass
        logger.warning("Transcription failed (%s): %s", response.status_code, detail or response.text[:300])
        raise TranscriptionError(f"Transcription failed: {detail or response.status_code}", 502)

    data = response.json()
    try:
        text = data["choices"][0]["message"].get("content") or ""
    except (KeyError, IndexError, TypeError):
        text = ""
    return {"text": text.strip(), "model": model, "usage": data.get("usage"), "engine": "cloud"}
