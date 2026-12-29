"""Local Whisper transcription for voice input (optional, much faster).

When the optional `local-voice` extra is installed (`uv sync --extra
local-voice`), recordings are transcribed on this machine with
faster-whisper instead of a cloud model. The default model is ivrit.ai's
Hebrew fine-tune of Whisper large-v3-turbo (~1.6 GB, downloaded once to
~/.cache/huggingface). On an NVIDIA GPU a live draft of a 15 s clip takes
about 0.4 s, which is what makes text appear while the user is speaking.

The model loads in a background thread at server start (and again on
demand). Until it is ready, `transcribe()` callers fall back to the cloud.
If CUDA can't be used the reason is logged and the model loads on the CPU
(int8) instead, which still works, only slower.

Audio arrives as bytes in any container the browser records (webm/opus,
mp4/aac, ogg, or the WAV the client builds itself) and is decoded in
memory with PyAV. Partial (live) clips are cut-off recordings, so a decode
error after some audio came through keeps what was decoded.

Env knobs:
  LOCAL_WHISPER              "0" turns the local engine off
  WHISPER_MODEL              default "ivrit-ai/whisper-large-v3-turbo-ct2"
  WHISPER_DEVICE             auto | cuda | cpu (default auto)
  WHISPER_COMPUTE_TYPE       default float16 on cuda, int8 on cpu
  WHISPER_BEAM_SIZE          default 5 (final transcript)
  WHISPER_PARTIAL_BEAM_SIZE  default 1 (live drafts)

Adapted from the voice input of the author's Bridgy app.
"""

from __future__ import annotations

import asyncio
import gc
import glob
import importlib.util
import io
import logging
import os
import re
import sys
import threading
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "ivrit-ai/whisper-large-v3-turbo-ct2"
SAMPLE_RATE = 16000
# Languages the default model handles well; anything else goes to the cloud.
SUPPORTED_LANGUAGES = {"he"}

_model: Any = None
_model_device = ""
_model_name = ""
_load_failed = False
_model_lock = threading.Lock()
_loader_lock = threading.Lock()
_loader_thread: Optional[threading.Thread] = None
_dll_dirs_done = False
_dll_handles: list = []
_inflight: Optional[asyncio.Semaphore] = None

# LRM, RLM, LRE, RLE, PDF, LRO, RLO, LRI, RLI, FSI, PDI: ivrit.ai's models
# learned from subtitles and sometimes emit these invisible bidi controls.
_BIDI_CONTROLS = dict.fromkeys(map(ord, "‎‏‪‫‬‭‮⁦⁧⁨⁩"))


class LocalWhisperError(RuntimeError):
    pass


def _env(name: str, default: str) -> str:
    value = os.getenv(name)
    return default if value is None else value.strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)) or default)
    except ValueError:
        return default


def is_installed() -> bool:
    """True when faster-whisper is importable and the engine isn't switched off."""
    if _env("LOCAL_WHISPER", "1") in {"0", "false", "off", "no"}:
        return False
    return importlib.util.find_spec("faster_whisper") is not None


def is_ready() -> bool:
    return _model is not None


def status() -> dict:
    return {
        "installed": is_installed(),
        "ready": is_ready(),
        "device": _model_device or None,
        "model": _model_name or None,
        "failed": _load_failed,
    }


# --- Model loading -------------------------------------------------------


def _add_cuda_dll_dirs() -> None:
    """Make the pip-installed CUDA libraries findable on Windows.

    ctranslate2 loads cuBLAS / cuDNN from the DLL search path, but the
    nvidia-cublas-cu12 / nvidia-cudnn-cu12 wheels put them under
    site-packages/nvidia/<lib>/bin. Both os.add_dll_directory and PATH are
    needed (the delay-load helper uses plain LoadLibrary).
    """
    global _dll_dirs_done
    if _dll_dirs_done or sys.platform != "win32":
        return
    _dll_dirs_done = True
    try:
        spec = importlib.util.find_spec("nvidia")
    except Exception:
        spec = None
    roots = list(spec.submodule_search_locations or []) if spec else []
    for root in roots:
        for directory in sorted(glob.glob(os.path.join(root, "*", "bin"))):
            if not os.path.isdir(directory):
                continue
            try:
                _dll_handles.append(os.add_dll_directory(directory))
            except OSError:
                pass
            os.environ["PATH"] = directory + os.pathsep + os.environ.get("PATH", "")


def _warmup(model: Any) -> None:
    """One tiny inference so a broken GPU path fails at load time, not on
    the user's first dictation. Also pays CUDA's one-time kernel setup."""
    import numpy as np

    silence = np.zeros(SAMPLE_RATE, dtype=np.float32)
    segments, _ = model.transcribe(
        silence, language="he", beam_size=1, vad_filter=False,
        without_timestamps=True, condition_on_previous_text=False, temperature=0.0,
    )
    for _ in segments:
        pass


def _cuda_visible() -> bool:
    try:
        import ctranslate2  # type: ignore

        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


def _load_cpu(whisper_cls: Any, name: str, compute_type: str) -> Any:
    threads = min(8, os.cpu_count() or 4)
    logger.info("[local-whisper] loading %s on cpu/%s", name, compute_type)
    return whisper_cls(name, device="cpu", compute_type=compute_type, cpu_threads=threads)


def _load_model() -> Any:
    global _model, _model_device, _model_name, _load_failed
    if _model is not None:
        return _model
    with _model_lock:
        if _model is not None:
            return _model
        from faster_whisper import WhisperModel  # type: ignore

        name = _env("WHISPER_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL
        device = (_env("WHISPER_DEVICE", "auto") or "auto").lower()
        compute_type = _env("WHISPER_COMPUTE_TYPE", "")
        started = time.perf_counter()
        try:
            if device == "auto":
                device = "cuda" if _cuda_visible() else "cpu"
            model = None
            if device == "cuda":
                try:
                    _add_cuda_dll_dirs()
                    logger.info("[local-whisper] loading %s on cuda/%s", name, compute_type or "float16")
                    model = WhisperModel(name, device="cuda", compute_type=compute_type or "float16")
                    _warmup(model)
                except Exception as exc:
                    logger.warning("[local-whisper] GPU unavailable, using CPU: %s: %s", type(exc).__name__, exc)
                    model = None
                    gc.collect()
                    device = "cpu"
            if model is None:
                model = _load_cpu(WhisperModel, name, compute_type if device == "cpu" and compute_type else "int8")
        except Exception:
            _load_failed = True
            raise
        _model, _model_device, _model_name = model, device, name
        logger.info("[local-whisper] ready on %s in %.1fs", device, time.perf_counter() - started)
        return _model


def _background_load() -> None:
    try:
        _load_model()
    except Exception:
        logger.exception("[local-whisper] model load failed; voice input will use the cloud")


def preload_in_background() -> None:
    """Start loading the model in a daemon thread (no-op if loaded, loading,
    failed before, or not installed). Safe to call at app startup."""
    global _loader_thread
    if _model is not None or _load_failed or not is_installed():
        return
    with _loader_lock:
        if _loader_thread is not None and _loader_thread.is_alive():
            return
        _loader_thread = threading.Thread(target=_background_load, name="local-whisper-load", daemon=True)
        _loader_thread.start()


# --- Audio decoding ------------------------------------------------------


def _decode_audio(data: bytes) -> Any:
    """Decode any container ffmpeg reads to 16 kHz mono float32, in memory."""
    import av  # type: ignore
    import numpy as np

    try:
        container = av.open(io.BytesIO(data), mode="r")
    except Exception as exc:
        raise LocalWhisperError(f"Could not read the audio: {exc}") from exc
    resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    out = io.BytesIO()
    try:
        with container:
            if not container.streams.audio:
                raise LocalWhisperError("The recording has no audio track")
            fifo = av.audio.fifo.AudioFifo()
            try:
                for frame in container.decode(audio=0):
                    frame.pts = None  # MediaRecorder timestamps can be non-monotonic
                    fifo.write(frame)
                    if fifo.samples >= 500000:
                        for chunk in resampler.resample(fifo.read()):
                            out.write(chunk.to_ndarray().tobytes())
            except av.error.FFmpegError as exc:
                if fifo.samples == 0 and out.tell() == 0:
                    raise LocalWhisperError(f"Could not decode the audio: {exc}") from exc
            if fifo.samples > 0:
                for chunk in resampler.resample(fifo.read()):
                    out.write(chunk.to_ndarray().tobytes())
            for chunk in resampler.resample(None):
                out.write(chunk.to_ndarray().tobytes())
    finally:
        # PyAV resamplers sit in reference cycles (SYSTRAN/faster-whisper#390).
        del resampler
        gc.collect()
    pcm = np.frombuffer(out.getbuffer(), dtype=np.int16)
    return pcm.astype(np.float32) / 32768.0


# --- Transcription -------------------------------------------------------


def _run(model: Any, audio: Any, language: str, partial: bool) -> str:
    if partial:
        # Live draft: greedy, one pass. The final request redoes the clip carefully.
        options = dict(
            beam_size=max(1, _env_int("WHISPER_PARTIAL_BEAM_SIZE", 1)),
            vad_filter=False,
            without_timestamps=True,
            temperature=0.0,
        )
    else:
        # Silero VAD drops silent stretches, where Whisper tends to make things up.
        options = dict(beam_size=max(1, _env_int("WHISPER_BEAM_SIZE", 5)), vad_filter=True)
    segments, _ = model.transcribe(
        audio,
        language=language,
        condition_on_previous_text=False,
        **options,
    )
    text = "".join(segment.text for segment in segments)
    text = text.translate(_BIDI_CONTROLS)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def _transcribe_sync(data: bytes, language: str, partial: bool) -> str:
    started = time.perf_counter()
    audio = _decode_audio(data)
    if audio.size < SAMPLE_RATE // 10:  # under 0.1 s: nothing to hear
        return ""
    text = _run(_load_model(), audio, language, partial)
    logger.info(
        "[local-whisper] %s %.1fs audio -> %d chars in %.2fs (%s)",
        "partial" if partial else "final", audio.size / SAMPLE_RATE, len(text),
        time.perf_counter() - started, _model_device,
    )
    return text


def _semaphore() -> asyncio.Semaphore:
    global _inflight
    if _inflight is None:
        _inflight = asyncio.Semaphore(1)
    return _inflight


async def transcribe(data: bytes, language: str, partial: bool) -> Optional[str]:
    """Transcribe locally, or return None when the caller should use the cloud
    (engine not ready yet). A live draft never waits: if another transcription
    is running it returns "" and the client simply tries again shortly.
    """
    if _model is None:
        preload_in_background()
        return None
    semaphore = _semaphore()
    if partial and semaphore.locked():
        return ""
    async with semaphore:
        return await asyncio.to_thread(_transcribe_sync, data, language, partial)
