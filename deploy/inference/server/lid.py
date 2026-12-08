"""Отдельный LID-сервис (language identification) — VoxLingua107 ECAPA-TDNN, onnxruntime CPU.

Endpoint — POST /v1/audio/language (multipart form-data: file). Аудио декодируется в 16 kHz
mono через ffmpeg (audio.py), модель качается в HF-кэш на первый старт (HF_HOME=/cache/hf).
"""
from contextlib import asynccontextmanager

from fastapi import FastAPI, File, HTTPException, UploadFile

import lid_model
from audio import decode_audio


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Специальный сервис: без модели смысла нет, поэтому падаем при загрузке (startupProbe не пройдёт).
    lid_model.load()
    yield


app = FastAPI(title="lid", lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/v1/audio/language")
def detect_language(file: UploadFile = File(...)):
    data = file.file.read()
    try:
        audio = decode_audio(data)
    except Exception as exc:  # ffmpeg упал — нечитаемое/битое аудио
        raise HTTPException(status_code=400, detail=f"audio decode failed: {exc}") from exc
    if audio.size == 0:
        raise HTTPException(status_code=400, detail="empty audio")

    pred = lid_model.predict(audio)
    if pred is None:
        raise HTTPException(status_code=500, detail="lid model unavailable")
    return {"language": pred["iso"], "name": pred["name"], "confidence": pred["confidence"]}
