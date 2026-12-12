"""Транскрибация Parakeet-TDT-0.6B-v3 (NVIDIA NeMo) на CUDA — запасной к Whisper.

Endpoint — OpenAI-совместимый /v1/audio/transcriptions (multipart: file, model, language).
Parakeet-TDT сам детектит язык и не даёт его закрепить — language принимаем для
совместимости контракта, но на инференс не передаём. Модель из HF-кэша (.nemo).
"""
import os
import tempfile
import threading
import time
from contextlib import asynccontextmanager

import numpy as np
import torch
from fastapi import FastAPI, File, Form, HTTPException, UploadFile

from audio import decode_audio

MODEL_ID = os.environ.get("PARAKEET_MODEL_ID", "nvidia/parakeet-tdt-0.6b-v3")
DEVICE = os.environ.get("PARAKEET_DEVICE", "cuda")

_model = None
_lock = threading.Lock()


def load():
    global _model
    import nemo.collections.asr as nemo_asr

    t0 = time.time()
    _model = nemo_asr.models.ASRModel.from_pretrained(MODEL_ID).to(DEVICE).eval()
    print(f"[parakeet] {MODEL_ID} on {DEVICE} ready in {time.time() - t0:.1f}s", flush=True)


@torch.no_grad()
def _transcribe(audio: np.ndarray) -> str:
    # NeMo transcribe принимает пути к файлам — пишем 16 kHz mono во временный WAV.
    import soundfile as sf

    with tempfile.NamedTemporaryFile(suffix=".wav") as f:
        sf.write(f.name, audio, 16000)
        results = _model.transcribe([f.name])
    text = getattr(results[0], "text", str(results[0])) if results else ""
    return text.strip()


@asynccontextmanager
async def lifespan(app: FastAPI):
    load()
    yield


app = FastAPI(title="transcription-parakeet", lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/v1/audio/transcriptions")
def transcribe(
    file: UploadFile = File(...),
    model: str = Form("parakeet-tdt-0.6b-v3"),
    language: str | None = Form(None),
):
    data = file.file.read()
    try:
        audio = decode_audio(data)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"audio decode failed: {exc}") from exc
    if audio.size == 0:
        raise HTTPException(status_code=400, detail="empty audio")

    t0 = time.time()
    with _lock:
        text = _transcribe(audio)
    dur = audio.size / 16000.0
    print(f"[parakeet] {dur:.1f}s audio -> {time.time() - t0:.1f}s", flush=True)
    return {"text": text}
