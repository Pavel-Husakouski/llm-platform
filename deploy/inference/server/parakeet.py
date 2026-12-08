"""Транскрибация Parakeet-TDT-0.6B-v3 (onnx-asr, ONNX Runtime CPU) — запасной к Whisper.

Endpoint — OpenAI-совместимый /v1/audio/transcriptions (multipart form-data: file, model,
language). Аудио декодируется в 16 kHz mono float32 через ffmpeg (audio.py). Модель скачивается
в HF-кэш на первый старт (HF_HOME=/cache/hf), дальше берётся из кэша.

Примечание: Parakeet-TDT-0.6B-v3 сам детектит язык и не даёт его закрепить — поле `language`
принимаем для совместимости контракта, но на инференс не передаём.
"""
import os
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, File, Form, HTTPException, UploadFile

from audio import decode_audio

MODEL_NAME = os.environ.get("PARAKEET_MODEL_NAME", "nemo-parakeet-tdt-0.6b-v3")
# Квантизация модели (не dtype входного массива — аудио всегда float32). Пустая строка/None —
# без квантизации (fp16/fp32). Если int8-варианта в репозитории нет, откатываемся на None.
QUANTIZATION = os.environ.get("PARAKEET_QUANTIZATION", "int8") or None

_model = None
# onnx-asr не документирует потокобезопасность recognize: sync-endpoint (threadpool) + lock,
# чтобы не гонять CPU-инференс параллельно.
_lock = threading.Lock()


def load():
    global _model
    import onnx_asr

    t0 = time.time()
    attempts = [QUANTIZATION] if QUANTIZATION else []
    attempts.append(None)
    last = None
    for q in attempts:
        try:
            _model = onnx_asr.load_model(MODEL_NAME, quantization=q)
            print(f"[parakeet] {MODEL_NAME} (quantization={q or 'none'}) ready in {time.time() - t0:.1f}s", flush=True)
            return
        except Exception as exc:  # int8-варианта нет — пробуем без квантизации
            last = exc
    raise RuntimeError(f"parakeet model load failed: {last}")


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
    except Exception as exc:  # ffmpeg упал — нечитаемое/битое аудио
        raise HTTPException(status_code=400, detail=f"audio decode failed: {exc}") from exc
    if audio.size == 0:
        raise HTTPException(status_code=400, detail="empty audio")

    # language не передаём: Parakeet детектит язык сам и не умеет его закреплять.
    t0 = time.time()
    with _lock:
        result = _model.recognize(audio, sample_rate=16000)
    text = getattr(result, "text", str(result))
    dur = audio.size / 16000.0
    print(f"[parakeet] {dur:.1f}s audio -> {time.time() - t0:.1f}s", flush=True)
    return {"text": text}
