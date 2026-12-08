"""Транскрибация Whisper (openvino-genai ASRPipeline) на Intel iGPU.

Endpoint — OpenAI-совместимый /v1/audio/transcriptions (multipart form-data:
file, model, language). Аудио декодируется в 16 kHz mono через ffmpeg.
"""
import os
import threading
import time
from contextlib import asynccontextmanager

import openvino_genai
from fastapi import FastAPI, File, Form, HTTPException, UploadFile

from audio import decode_audio

MODEL_PATH = os.environ.get("TRANSCRIPTION_MODEL_PATH", "/models/whisper-large-v3-turbo-int8")
DEVICE = os.environ.get("TRANSCRIPTION_DEVICE", "GPU")
# Язык по умолчанию (когда language не передан): "ru". У Whisper авто-детект на коротких/смешанных
# роликах ошибается, поэтому по умолчанию русский; авто-детект — по явному language="auto" (или пустому).
DEFAULT_LANGUAGE = os.environ.get("TRANSCRIPTION_DEFAULT_LANGUAGE", "ru")

_pipe = None
# ASRPipeline не потокобезопасен, generate блокирующий: sync-endpoint (threadpool) + lock,
# чтобы не блокировать event loop и не гонять GPU-инференс параллельно.
_lock = threading.Lock()


def load():
    global _pipe
    t0 = time.time()
    try:
        _pipe = openvino_genai.ASRPipeline(MODEL_PATH, DEVICE)
    except AttributeError:  # старые версии openvino-genai
        _pipe = openvino_genai.WhisperPipeline(MODEL_PATH, DEVICE)
    print(f"[transcription] {MODEL_PATH} on {DEVICE} ready in {time.time() - t0:.1f}s", flush=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    load()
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
    except Exception as exc:  # ffmpeg упал — нечитаемое/битое аудио
        raise HTTPException(status_code=400, detail=f"audio decode failed: {exc}") from exc
    if audio.size == 0:
        raise HTTPException(status_code=400, detail="empty audio")

    kwargs = {"task": "transcribe"}
    # language: None -> дефолт (ru); "" или "auto" -> нативный авто-детект Whisper (язык не передаём);
    # иначе -> явный язык (lowercase, как ждёт Whisper).
    lang = language if language is not None else DEFAULT_LANGUAGE
    lang = (lang or "").strip().lower()
    if lang and lang != "auto":
        kwargs["language"] = lang

    t0 = time.time()
    with _lock:
        result = _pipe.generate(audio, **kwargs)
    text = getattr(result, "text", str(result))
    dur = audio.size / 16000.0
    print(f"[transcription] {dur:.1f}s audio -> {time.time() - t0:.1f}s", flush=True)
    return {"text": text}
