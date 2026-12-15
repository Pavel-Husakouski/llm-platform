"""Транскрибация Whisper-large-v3-turbo (faster-whisper/CTranslate2) на NVIDIA CUDA.

Endpoint — OpenAI-совместимый /v1/audio/transcriptions (multipart: file, model, language).
Аудио декодируется в 16 kHz mono через ffmpeg (audio.py). language=auto детектится
отдельным LID (lid_model), как раньше.

Каждый запрос пишет одну JSON-строку `transcription_request` (и отдельную
`transcription_error` при ошибке) с `cid`/`turnId` из заголовков
`X-Correlation-Id`/`X-Request-Id`; текст транскрипта в лог не попадает (только `textLen`).
"""
import logging
import os
import threading
import time
from contextlib import asynccontextmanager

from faster_whisper import WhisperModel
from fastapi import FastAPI, File, Form, Header, HTTPException, Response, UploadFile

import jsonlog
import lid_model
from audio import decode_audio

MODEL_ID = os.environ.get("TRANSCRIPTION_MODEL_ID", "openai/whisper-large-v3-turbo")
DEVICE = os.environ.get("TRANSCRIPTION_DEVICE", "cuda")
COMPUTE_TYPE = os.environ.get("TRANSCRIPTION_COMPUTE_TYPE", "float16")
DEFAULT_LANGUAGE = os.environ.get("TRANSCRIPTION_DEFAULT_LANGUAGE", "ru")

log = logging.getLogger("transcription")
jsonlog.configure_logger(log, "TRANSCRIPTION_LOG_LEVEL", "INFO")

_model = None
_lock = threading.Lock()


def _ms(seconds: float) -> float:
    return round(seconds * 1000.0, 2)


def _http_error(status: int, detail: str, trace_id: str | None) -> HTTPException:
    kwargs = {"headers": {"X-Turn-Id": trace_id}} if trace_id else {}
    return HTTPException(status_code=status, detail=detail, **kwargs)


def _emit_error(
    *,
    cid: str | None,
    request_id: str | None,
    trace_id: str | None,
    model: str,
    nbytes: int,
    status: int,
    error: str,
    t_start: float,
    decode_ms: float | None = None,
    transcribe_ms: float | None = None,
) -> None:
    record = jsonlog.transcription_error_record(
        cid=cid,
        request_id=request_id,
        trace_id=trace_id,
        model=model,
        nbytes=nbytes,
        status=status,
        error=error,
        decode_ms=decode_ms,
        transcribe_ms=transcribe_ms,
        total_ms=_ms(time.perf_counter() - t_start),
    )
    jsonlog.emit(log, record)


def load():
    global _model
    t0 = time.time()
    _model = WhisperModel(MODEL_ID, device=DEVICE, compute_type=COMPUTE_TYPE)
    jsonlog.emit(log, jsonlog.make_record(
        jsonlog.SERVICE_TRANSCRIPTION, "model.ready", "INFO",
        model=MODEL_ID, device=DEVICE, computeType=COMPUTE_TYPE,
        loadMs=round((time.time() - t0) * 1000.0, 1),
    ))


@asynccontextmanager
async def lifespan(app: FastAPI):
    load()
    try:
        lid_model.load()
    except Exception as exc:
        jsonlog.emit(log, jsonlog.make_record(
            jsonlog.SERVICE_TRANSCRIPTION, "lid.load_failed", "WARNING",
            error=str(exc), fallbackLanguage=DEFAULT_LANGUAGE,
        ))
    yield


app = FastAPI(title="transcription", lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/v1/audio/transcriptions")
def transcribe(
    response: Response,
    file: UploadFile = File(...),
    model: str = Form("whisper-large-v3-turbo"),
    language: str | None = Form(None),
    x_correlation_id: str | None = Header(None, alias="X-Correlation-Id"),
    x_request_id: str | None = Header(None, alias="X-Request-Id"),
):
    t_start = time.perf_counter()
    cid = jsonlog.normalize_id(x_correlation_id)
    request_id = jsonlog.normalize_id(x_request_id)
    trace_id = jsonlog.otel_trace_id(request_id, cid)
    if trace_id is not None:
        response.headers["X-Turn-Id"] = trace_id
    data = file.file.read()
    nbytes = len(data)
    language_requested = language if language is not None else DEFAULT_LANGUAGE
    language_effective: str | None = None
    decode_ms: float | None = None
    transcribe_ms: float | None = None
    audio_ms: float | None = None
    text_len = 0
    status = 500
    try:
        t_decode = time.perf_counter()
        try:
            audio = decode_audio(data)
        except Exception as exc:
            decode_ms = _ms(time.perf_counter() - t_decode)
            status = 400
            error = f"audio decode failed: {exc}"
            _emit_error(
                cid=cid, request_id=request_id, trace_id=trace_id, model=model,
                nbytes=nbytes, status=status, error=error, t_start=t_start,
                decode_ms=decode_ms,
            )
            raise _http_error(status, error, trace_id) from exc
        decode_ms = _ms(time.perf_counter() - t_decode)

        if audio.size == 0:
            status = 400
            _emit_error(
                cid=cid, request_id=request_id, trace_id=trace_id, model=model,
                nbytes=nbytes, status=status, error="empty audio", t_start=t_start,
                decode_ms=decode_ms,
            )
            raise _http_error(status, "empty audio", trace_id)
        audio_ms = round(audio.size / 16.0, 1)

        kwargs = {"task": "transcribe"}
        lang = (language_requested or "").strip().lower()
        effective = "native"
        if lang in ("", "auto"):
            detected = lid_model.detect_whisper_language(audio)
            if detected:
                kwargs["language"] = detected
                effective = detected
        else:
            kwargs["language"] = lang
            effective = lang
        language_effective = effective

        t_transcribe = time.perf_counter()
        try:
            with _lock:
                segments, _info = _model.transcribe(audio, **kwargs)
                text = "".join(seg.text for seg in segments).strip()
        except Exception as exc:
            transcribe_ms = _ms(time.perf_counter() - t_transcribe)
            status = 500
            error = f"transcription failed: {exc}"
            _emit_error(
                cid=cid, request_id=request_id, trace_id=trace_id, model=model,
                nbytes=nbytes, status=status, error=error, t_start=t_start,
                decode_ms=decode_ms, transcribe_ms=transcribe_ms,
            )
            raise _http_error(status, error, trace_id) from exc
        transcribe_ms = _ms(time.perf_counter() - t_transcribe)
        text_len = len(text)
        status = 200
        return {"text": text}
    finally:
        jsonlog.emit(log, jsonlog.transcription_request_record(
            cid=cid,
            request_id=request_id,
            trace_id=trace_id,
            model=model,
            nbytes=nbytes,
            audio_ms=audio_ms,
            decode_ms=decode_ms,
            transcribe_ms=transcribe_ms,
            total_ms=_ms(time.perf_counter() - t_start),
            language_requested=language_requested,
            language_effective=language_effective,
            text_len=text_len,
            status=status,
        ))
