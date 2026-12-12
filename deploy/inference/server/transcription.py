"""Транскрибация Whisper-large-v3-turbo (faster-whisper/CTranslate2) на NVIDIA CUDA.

Endpoint — OpenAI-совместимый /v1/audio/transcriptions (multipart: file, model, language).
Аудио декодируется в 16 kHz mono через ffmpeg (audio.py). language=auto детектится
отдельным LID (lid_model), как раньше.
"""
import os
import threading
import time
from contextlib import asynccontextmanager

from faster_whisper import WhisperModel
from fastapi import FastAPI, File, Form, HTTPException, UploadFile

import lid_model
from audio import decode_audio

MODEL_ID = os.environ.get("TRANSCRIPTION_MODEL_ID", "openai/whisper-large-v3-turbo")
DEVICE = os.environ.get("TRANSCRIPTION_DEVICE", "cuda")
COMPUTE_TYPE = os.environ.get("TRANSCRIPTION_COMPUTE_TYPE", "float16")
DEFAULT_LANGUAGE = os.environ.get("TRANSCRIPTION_DEFAULT_LANGUAGE", "ru")

_model = None
_lock = threading.Lock()


def load():
    global _model
    t0 = time.time()
    _model = WhisperModel(MODEL_ID, device=DEVICE, compute_type=COMPUTE_TYPE)
    print(f"[transcription] {MODEL_ID} on {DEVICE}/{COMPUTE_TYPE} ready in {time.time() - t0:.1f}s", flush=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    load()
    try:
        lid_model.load()
    except Exception as exc:
        print(f"[transcription] LID load failed (auto -> {DEFAULT_LANGUAGE}): {exc}", flush=True)
    yield


app = FastAPI(title="transcription", lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/v1/audio/transcriptions")
def transcribe(
    file: UploadFile = File(...),
    model: str = Form("whisper-large-v3-turbo"),
    language: str | None = Form(None),
):
    data = file.file.read()
    try:
        audio = decode_audio(data)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"audio decode failed: {exc}") from exc
    if audio.size == 0:
        raise HTTPException(status_code=400, detail="empty audio")

    kwargs = {"task": "transcribe"}
    lang = language if language is not None else DEFAULT_LANGUAGE
    lang = (lang or "").strip().lower()
    effective = "native"
    if lang in ("", "auto"):
        detected = lid_model.detect_whisper_language(audio)
        if detected:
            kwargs["language"] = detected
            effective = detected
    else:
        kwargs["language"] = lang
        effective = lang

    t0 = time.time()
    with _lock:
        segments, _info = _model.transcribe(audio, **kwargs)
        text = "".join(seg.text for seg in segments).strip()
    dur = audio.size / 16000.0
    print(f"[transcription] {dur:.1f}s audio ({effective}) -> {time.time() - t0:.1f}s", flush=True)
    return {"text": text}
