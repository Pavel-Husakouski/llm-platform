"""Единый JSON-лог (одна строка = один JSON) и хелперы наблюдаемости.

Модуль не тянет тяжёлых зависимостей, поэтому его можно тестировать локально
без fastapi/faster-whisper/torch. Лог-строки обоих сервисов (transcription,
streaming-asr) собираются здесь, чтобы формат полей был в одном месте.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any

SERVICE_TRANSCRIPTION = "transcription"
SERVICE_STREAMING = "streaming-asr"


def utc_ts(epoch_ms: float | None = None) -> str:
    """Wall-clock ISO-таймстемп UTC с миллисекундами (2026-12-15T12:34:56.789Z)."""
    if epoch_ms is None:
        dt = datetime.now(timezone.utc)
    else:
        dt = datetime.fromtimestamp(epoch_ms / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def normalize_id(value: str | None) -> str | None:
    """Заголовок корреляции: пустая строка/пробелы -> None."""
    if value is None:
        return None
    value = value.strip()
    return value or None


def otel_trace_id(turn_id: str | None, correlation_id: str | None = None) -> str | None:
    """32-hex OTEL/Langfuse trace id: 32-hex как есть, иначе sha256(turnId)[:32].

    Должно совпадать с voice-demo `toOtelTraceId`: при отсутствии turnId берётся
    cid, чтобы обе стороны считали один и тот же id.
    """
    raw = normalize_id(turn_id)
    if raw is not None and re.fullmatch(r"[0-9a-fA-F]{32}", raw):
        return raw.lower()
    source = raw or normalize_id(correlation_id)
    if source is None:
        return None
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:32]


def dumps(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def make_record(
    service: str,
    event: str,
    level: str = "INFO",
    ts: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "ts": ts or utc_ts(),
        "service": service,
        "level": level.upper(),
        "event": event,
    }
    record.update(fields)
    return record


def configure_logger(logger: logging.Logger, env_var: str, default_level: str = "INFO") -> None:
    """JSON-only вывод в stderr: префикс logging.Formatter не добавляется."""
    level_name = os.getenv(env_var, default_level).upper()
    level = getattr(logging, level_name, logging.INFO)
    if not any(getattr(h, "_jsonlog", False) for h in logger.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler._jsonlog = True  # type: ignore[attr-defined]
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False


def emit(logger: logging.Logger, record: dict[str, Any]) -> None:
    level = getattr(logging, str(record.get("level", "INFO")).upper(), logging.INFO)
    logger.log(level, dumps(record))


# ---------------------------------------------------------------------------
# Transcription: request / error логи
# ---------------------------------------------------------------------------
def transcription_request_record(
    *,
    cid: str | None,
    request_id: str | None,
    model: str,
    nbytes: int,
    audio_ms: float | None,
    decode_ms: float | None,
    transcribe_ms: float | None,
    total_ms: float | None,
    language_requested: str | None,
    language_effective: str | None,
    text_len: int,
    status: int,
    trace_id: str | None = None,
    ts: str | None = None,
) -> dict[str, Any]:
    level = "ERROR" if status >= 400 else "INFO"
    return make_record(
        SERVICE_TRANSCRIPTION,
        "transcription_request",
        level,
        ts=ts,
        cid=cid,
        requestId=request_id,
        turnId=request_id,
        traceId=trace_id,
        model=model,
        bytes=nbytes,
        audioMs=audio_ms,
        decodeMs=decode_ms,
        transcribeMs=transcribe_ms,
        totalMs=total_ms,
        languageRequested=language_requested,
        languageEffective=language_effective,
        textLen=text_len,
        status=status,
    )


def transcription_error_record(
    *,
    cid: str | None,
    request_id: str | None,
    model: str,
    nbytes: int,
    status: int,
    error: str,
    decode_ms: float | None = None,
    transcribe_ms: float | None = None,
    total_ms: float | None = None,
    trace_id: str | None = None,
    ts: str | None = None,
) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "cid": cid,
        "requestId": request_id,
        "turnId": request_id,
        "traceId": trace_id,
        "model": model,
        "bytes": nbytes,
        "status": status,
        "error": error,
    }
    if decode_ms is not None:
        fields["decodeMs"] = decode_ms
    if transcribe_ms is not None:
        fields["transcribeMs"] = transcribe_ms
    if total_ms is not None:
        fields["totalMs"] = total_ms
    return make_record(SERVICE_TRANSCRIPTION, "transcription_error", "ERROR", ts=ts, **fields)


# ---------------------------------------------------------------------------
# Streaming ASR: события фразы + аудио-статистика
# ---------------------------------------------------------------------------
def stream_event_record(
    event: dict[str, Any],
    *,
    cid: str | None,
    consumer_id: str | None,
    worker: int | None,
    gen: int | None = None,
    log_text: bool = False,
    telemetry: dict[str, Any] | None = None,
    session_language: str | None = None,
    mono_ms: int | None = None,
    ts: str | None = None,
) -> dict[str, Any]:
    """Превратить WS-событие воркера в JSON-запись лога.

    Секретный/приватный текст: при log_text=False в лог попадает только
    `<N chars>`; исходное событие для клиента не меняется.
    """
    kind = str(event.get("type") or "event")
    level = "ERROR" if kind == "error" else "INFO"
    record = make_record(
        SERVICE_STREAMING,
        kind,
        level,
        ts=ts,
        monoMs=mono_ms,
        tMs=event.get("tMs"),
        cid=cid,
        turnId=event.get("turnId"),
        consumerId=consumer_id,
        worker=worker,
        gen=event.get("gen", gen),
        utteranceId=event.get("utteranceId"),
    )
    if "text" in event:
        text = event.get("text")
        if isinstance(text, str):
            record["textLen"] = len(text)
            record["text"] = text if log_text else f"<{len(text)} chars>"
        else:
            record["textLen"] = None
            record["text"] = text
    language = event.get("language") or session_language
    if language is not None:
        record["language"] = language
    if kind == "partial":
        record["sinceSpeechStartMs"] = event.get("sinceSpeechStartMs")
        record["sinceLastPartialMs"] = event.get("sinceLastPartialMs")
    elif kind == "final":
        record["startMs"] = event.get("startMs")
        record["endMs"] = event.get("endMs")
        record["durationMs"] = event.get("durationMs")
        if "finalizeLatencyMs" in event:
            record["finalizeLatencyMs"] = event.get("finalizeLatencyMs")
        record["forced"] = bool(event.get("forced", False))
        record["deferred"] = bool(event.get("deferred", False))
    elif kind == "error":
        if "code" in event:
            record["code"] = event.get("code")
        if "message" in event:
            record["message"] = event.get("message")
    if telemetry:
        record["backlogMs"] = telemetry.get("backlogMs")
        record["processedMs"] = telemetry.get("processedMs")
        record["engineQueueChunks"] = telemetry.get("engineQueueChunks")
    return record


def audio_summary_record(
    *,
    cid: str | None,
    consumer_id: str | None,
    worker: int | None,
    gen: int | None,
    stats: "AudioStats",
    mono_ms: int,
    level: str = "INFO",
    ts: str | None = None,
) -> dict[str, Any]:
    summary = stats.summary(mono_ms)
    return make_record(
        SERVICE_STREAMING,
        "audio.summary",
        level,
        ts=ts,
        monoMs=mono_ms,
        cid=cid,
        consumerId=consumer_id,
        worker=worker,
        gen=gen,
        **summary,
    )


class AudioStats:
    """Счётчики входящего аудио потока: кадры, байты, максимальная пауза."""

    def __init__(self) -> None:
        self.frames = 0
        self.bytes = 0
        self.max_gap_ms: int = 0
        self.last_frame_mono_ms: int | None = None

    def on_frame(self, nbytes: int, mono_ms: int) -> int | None:
        gap: int | None = None
        if self.last_frame_mono_ms is not None:
            gap = max(0, mono_ms - self.last_frame_mono_ms)
            if gap > self.max_gap_ms:
                self.max_gap_ms = gap
        self.frames += 1
        self.bytes += nbytes
        self.last_frame_mono_ms = mono_ms
        return gap

    def summary(self, mono_ms: int) -> dict[str, Any]:
        last_ago = (
            None
            if self.last_frame_mono_ms is None
            else max(0, mono_ms - self.last_frame_mono_ms)
        )
        return {
            "frames": self.frames,
            "bytes": self.bytes,
            "maxGapMs": self.max_gap_ms,
            "lastFrameAgoMs": last_ago,
        }
