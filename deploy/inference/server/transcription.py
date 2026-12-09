"""Транскрибация Whisper (openvino-genai ASRPipeline) на Intel iGPU.

Endpoint — OpenAI-совместимый /v1/audio/transcriptions (multipart form-data:
file, model, language). Аудио декодируется в 16 kHz mono через ffmpeg.

language=auto (или пустой) детектится отдельным LID (lid_model), а не нативным детектом
Whisper — тот слабее на коротких/смешанных роликах.
"""
import os
import threading
import time
from contextlib import asynccontextmanager

import openvino_genai
from fastapi import FastAPI, File, Form, HTTPException, UploadFile

import lid_model
from audio import decode_audio

MODEL_PATH = os.environ.get("TRANSCRIPTION_MODEL_PATH", "/models/whisper-large-v3-turbo-int8")
DEVICE = os.environ.get("TRANSCRIPTION_DEVICE", "GPU")
# Язык по умолчанию (когда language не передан): "ru".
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
    try:
        lid_model.load()
    except Exception as exc:  # LID не загрузился — обслуживаем без него (auto -> ru)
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
    except Exception as exc:  # ffmpeg упал — нечитаемое/битое аудио
        raise HTTPException(status_code=400, detail=f"audio decode failed: {exc}") from exc
    if audio.size == 0:
        raise HTTPException(status_code=400, detail="empty audio")

    kwargs = {"task": "transcribe"}
    # language: None -> дефолт (ru); ""/"auto" -> LID-детект, а на промахе язык не форсим
    # (нативный детект Whisper) — фолбек на ru давал «перевод» на нерусской речи;
    # иначе -> явный язык (lowercase).
    lang = language if language is not None else DEFAULT_LANGUAGE
    lang = (lang or "").strip().lower()
    effective = "native"  # что реально ушло в Whisper (для лога)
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
        result = _pipe.generate(audio, **kwargs)
    text = getattr(result, "text", str(result))
    dur = audio.size / 16000.0
    print(f"[transcription] {dur:.1f}s audio ({effective}) -> {time.time() - t0:.1f}s", flush=True)
    return {"text": text}
