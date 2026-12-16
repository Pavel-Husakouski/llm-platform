"""Streaming ASR WebSocket-сервис: `/v1/stream`.

Архитектура:
  - родительский процесс (FastAPI/uvicorn) держит WS, auth, лимиты и метрики;
  - пул из N процессов-воркеров, каждый грузит свою копию модели (FP16) и
    обслуживает один активный стрим за раз;
  - воркер получает PCM-чанки, гоняет Silero VAD + Nemotron и отдаёт события
    `ready/speech.start/partial/final/speech.end/error`.

Аудио и текст не логируются; только длины/тайминги.
"""
from __future__ import annotations

import asyncio
import json
import logging
import multiprocessing as mp
import os
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from typing import Any

from fastapi import FastAPI, WebSocket
from fastapi.responses import JSONResponse, PlainTextResponse

import jsonlog
from asr import DEFAULT_MODEL, normalize_language
from vad import VadConfig

log = logging.getLogger("streaming-asr")


def _configure_logging() -> None:
    """JSON-логи сервиса и воркеров в stderr (uvicorn root не трогает)."""
    jsonlog.configure_logger(log, "STREAMING_LOG_LEVEL", "INFO")


_configure_logging()
SAMPLE_RATE = 16_000
MAX_FRAME_BYTES = SAMPLE_RATE * 2  # 1 с PCM16 — защита от гигантских фреймов


def _emit_log(event: str, level: str = "INFO", **fields: Any) -> None:
    jsonlog.emit(log, jsonlog.make_record(jsonlog.SERVICE_STREAMING, event, level, **fields))


def _load_consumers() -> dict[str, str]:
    try:
        value = json.loads(os.getenv("STREAMING_CONSUMERS", "{}"))
        return value if isinstance(value, dict) else {}
    except json.JSONDecodeError:
        _emit_log("config.warning", "WARNING", message="STREAMING_CONSUMERS is not valid JSON; auth map is empty")
        return {}


# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------
@dataclass
class Settings:
    model: str = field(default_factory=lambda: os.getenv("STREAMING_MODEL", DEFAULT_MODEL))
    dtype: str = field(default_factory=lambda: os.getenv("STREAMING_DTYPE", "fp16"))
    lookahead: int = field(default_factory=lambda: int(os.getenv("STREAMING_LOOKAHEAD", "6")))
    workers: int = field(default_factory=lambda: int(os.getenv("STREAMING_WORKERS", "2")))
    max_sessions: int = field(default_factory=lambda: int(os.getenv("STREAMING_MAX_SESSIONS", "2")))
    max_per_consumer: int = field(
        default_factory=lambda: int(os.getenv("STREAMING_MAX_SESSIONS_PER_CONSUMER", "1"))
    )
    auth_token: str = field(default_factory=lambda: os.getenv("STREAMING_AUTH_TOKEN", ""))
    log_text: bool = field(
        default_factory=lambda: os.getenv("STREAMING_LOG_TEXT", "0").lower() in ("1", "true", "yes")
    )
    audio_gap_ms: int = field(default_factory=lambda: int(os.getenv("STREAMING_AUDIO_GAP_MS", "1000")))
    backpressure_ms: float = field(
        default_factory=lambda: float(os.getenv("STREAMING_BACKPRESSURE_MS", "1500"))
    )
    send_backpressure_ms: float = field(
        default_factory=lambda: float(os.getenv("STREAMING_SEND_BACKPRESSURE_MS", "100"))
    )
    pause_gating: bool = field(
        default_factory=lambda: os.getenv("STREAMING_PAUSE_GATING", "1").lower() in ("1", "true", "yes")
    )
    idle_reset_ms: int = field(default_factory=lambda: int(os.getenv("STREAMING_IDLE_RESET_MS", "2000")))
    consumers: dict[str, str] = field(default_factory=lambda: _load_consumers())
    vad: VadConfig = field(default_factory=lambda: VadConfig(
        threshold=float(os.getenv("VAD_THRESHOLD", "0.5")),
        min_speech_ms=int(os.getenv("VAD_MIN_SPEECH_MS", "150")),
        min_silence_ms=int(os.getenv("VAD_MIN_SILENCE_MS", "500")),
        speech_pad_ms=int(os.getenv("VAD_SPEECH_PAD_MS", "100")),
        pre_roll_ms=int(os.getenv("VAD_PRE_ROLL_MS", "500")),
    ))


settings = Settings()


def _log_worker_event(
    worker_index: int,
    event: dict[str, Any],
    *,
    cid: str | None,
    consumer_id: str,
    session_language: str | None,
    telemetry: dict[str, Any] | None = None,
    gen: int | None = None,
) -> None:
    """Пишем событие воркера одной JSON-строкой (формат — jsonlog.stream_event_record)."""
    record = jsonlog.stream_event_record(
        event,
        cid=cid,
        consumer_id=consumer_id,
        worker=worker_index,
        gen=gen,
        log_text=settings.log_text,
        telemetry=telemetry,
        session_language=session_language,
        mono_ms=now_ms(),
    )
    jsonlog.emit(log, record)


def _remote_addr(websocket: WebSocket) -> str | None:
    client = getattr(websocket, "client", None)
    if client is None:
        return None
    host = getattr(client, "host", None)
    port = getattr(client, "port", None)
    if host is None:
        return str(client)
    return f"{host}:{port}" if port is not None else str(host)


# ---------------------------------------------------------------------------
# PCM
# ---------------------------------------------------------------------------
def pcm16_to_float(pcm: bytes) -> list[float]:
    try:
        import numpy as np

        return (np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768.0).tolist()
    except ImportError:  # pragma: no cover - в образе numpy есть
        from array import array
        import sys

        samples = array("h")
        samples.frombytes(pcm)
        if sys.byteorder != "little":
            samples.byteswap()
        return [value / 32768.0 for value in samples]


def now_ms() -> int:
    return int(time.monotonic() * 1000)


# ---------------------------------------------------------------------------
# Worker process
# ---------------------------------------------------------------------------
def _send_state_events(evt_conn, state, events: list[dict[str, Any]]) -> None:
    for event in events:
        payload = dict(event)
        if state is not None:
            payload["_telemetry"] = state.telemetry()
        evt_conn.send(payload)


def _drain_lifecycle(state, worker_index: int, session_cid: str | None) -> None:
    if state is None:
        return
    drain = getattr(state, "drain_lifecycle", None)
    if not callable(drain):
        return
    for item in drain():
        fields = dict(item)
        event = fields.pop("event")
        level = "ERROR" if event.endswith("error") else "INFO"
        _emit_log(event, level, worker=worker_index, cid=session_cid, monoMs=now_ms(), **fields)


def _worker_main(cmd_conn, evt_conn, cfg: dict[str, Any], worker_index: int) -> None:
    try:
        from asr import SessionConfig, SessionStateMachine, TransformersAsrEngine
        from vad import EndpointingVad, SileroVadProbability

        engine = TransformersAsrEngine(
            model_id=cfg["model"], dtype=cfg["dtype"], lookahead=cfg["lookahead"]
        )
        engine.load()
        probability = SileroVadProbability()
        _emit_log(
            "worker.ready", worker=worker_index, model=cfg["model"],
            vramBytes=engine.vram_bytes, lookaheadMs=engine.lookahead_ms,
            monoMs=now_ms(),
        )
        evt_conn.send({
            "type": "worker.ready",
            "model": cfg["model"],
            "vramBytes": engine.vram_bytes,
            "lookaheadMs": engine.lookahead_ms,
        })
    except BaseException as exc:  # noqa: BLE001 - сообщаем родителю и выходим
        _emit_log("worker.error", "ERROR", worker=worker_index, error=str(exc), monoMs=now_ms())
        try:
            evt_conn.send({"type": "worker.error", "message": str(exc)})
        except Exception:
            pass
        return

    def make_state(gen: int, language: str, make_vad=None):
        vad = make_vad() if make_vad is not None else EndpointingVad(probability, VadConfig(**cfg["vad"]))
        config = SessionConfig(
            pause_gating=bool(cfg.get("pause_gating", True)),
            pre_roll_ms=int(cfg.get("pre_roll_ms", 0)),
            idle_reset_ms=int(cfg.get("idle_reset_ms", 2000)),
        )
        return SessionStateMachine(engine, vad, gen=gen, config=config, language=language)

    state: SessionStateMachine | None = None
    session_cid: str | None = None
    try:
        while True:
            try:
                msg = cmd_conn.recv()
            except (EOFError, OSError):
                break
            command = msg.get("cmd")
            try:
                if command == "start":
                    session_cid = jsonlog.normalize_id(msg.get("cid"))
                    language = normalize_language(msg.get("language", "auto"))
                    gen = int(msg.get("gen", 1))
                    engine.start(language)
                    state = make_state(gen, language)
                    _emit_log(
                        "worker.start", worker=worker_index, cid=session_cid,
                        gen=gen, language=language, monoMs=now_ms(),
                    )
                    evt_conn.send({"type": "session.started"})
                elif command == "audio" and state is not None:
                    events = state.on_audio(pcm16_to_float(msg["pcm"]), now_ms())
                    _send_state_events(evt_conn, state, events)
                    _drain_lifecycle(state, worker_index, session_cid)
                    engine.ensure_healthy()
                elif command == "flush" and state is not None:
                    _emit_log(
                        "worker.flush", worker=worker_index, cid=session_cid,
                        gen=state.gen, monoMs=now_ms(),
                    )
                    events = state.on_flush(now_ms())
                    _send_state_events(evt_conn, state, events)
                    _drain_lifecycle(state, worker_index, session_cid)
                    engine.ensure_healthy()
                elif command == "reset":
                    gen = int(msg.get("gen", 1))
                    if msg.get("cid") is not None:
                        session_cid = jsonlog.normalize_id(msg.get("cid"))
                    language = normalize_language(msg.get("language", "auto"))
                    _emit_log(
                        "worker.reset", worker=worker_index, cid=session_cid,
                        gen=gen, language=language, monoMs=now_ms(),
                    )
                    if state is None:
                        engine.start(language)
                        state = make_state(gen, language)
                        ready = {
                            "type": "ready", "gen": gen, "engine": "transformers",
                            "model": cfg["model"], "sampleRate": 16000,
                        }
                        _send_state_events(evt_conn, state, [ready])
                    else:
                        events = state.on_reset(gen, language)
                        _send_state_events(evt_conn, state, events)
                        _drain_lifecycle(state, worker_index, session_cid)
                elif command == "stop":
                    _emit_log(
                        "worker.stop", worker=worker_index, cid=session_cid,
                        gen=getattr(state, "gen", None) if state is not None else None,
                        monoMs=now_ms(),
                    )
                    if state is not None:
                        state.on_close()
                        state = None
                    session_cid = None
                    evt_conn.send({"type": "session.stopped"})
                elif command == "shutdown":
                    _emit_log(
                        "worker.shutdown", worker=worker_index, cid=session_cid,
                        monoMs=now_ms(),
                    )
                    if state is not None:
                        state.on_close()
                        state = None
                    break
            except BaseException as exc:  # noqa: BLE001 - не роняем воркер
                _emit_log(
                    "worker.error", "ERROR", worker=worker_index, cid=session_cid,
                    command=command, error=str(exc), monoMs=now_ms(),
                )
                err_gen = getattr(state, "gen", 0) if state is not None else 0
                if state is not None:
                    state.on_close()
                    state = None
                try:
                    evt_conn.send({
                        "type": "error", "gen": err_gen, "code": "ASR_MODEL_ERROR",
                        "message": str(exc),
                    })
                except (EOFError, OSError):
                    break
    finally:
        try:
            engine.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Worker pool
# ---------------------------------------------------------------------------
class Worker:
    def __init__(self, context, cfg: dict[str, Any], index: int):
        self.index = index
        self.cmd_parent, cmd_child = context.Pipe()
        self.evt_parent, evt_child = context.Pipe()
        self.process = context.Process(
            target=_worker_main, args=(cmd_child, evt_child, cfg, index), daemon=True
        )
        self.process.name = f"asr-worker-{index}"
        self.busy = False
        self.ready = False
        self.info: dict[str, Any] = {}

    def start(self) -> None:
        self.process.start()

    def wait_ready(self, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.evt_parent.poll(0.5):
                try:
                    message = self.evt_parent.recv()
                except (EOFError, OSError):
                    return False
                if message.get("type") == "worker.ready":
                    self.ready = True
                    self.info = message
                    return True
                if message.get("type") == "worker.error":
                    _emit_log(
                        "worker.load_error", "ERROR", worker=self.index,
                        error=message.get("message"), monoMs=now_ms(),
                    )
                    return False
            if not self.process.is_alive():
                return False
        return False

    def send(self, message: dict[str, Any]) -> None:
        self.cmd_parent.send(message)

    def drain_until_stopped(self, timeout_s: float = 2.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if not self.evt_parent.poll(0.05):
                continue
            try:
                if self.evt_parent.recv().get("type") == "session.stopped":
                    return
            except (EOFError, OSError):
                return

    def stop(self) -> None:
        try:
            self.send({"cmd": "shutdown"})
        except (EOFError, OSError):
            pass
        self.process.join(timeout=5)
        if self.process.is_alive():
            self.process.terminate()


class WorkerPool:
    def __init__(self, size: int, cfg: dict[str, Any]):
        self.context = mp.get_context("spawn")
        self.workers = [Worker(self.context, cfg, index) for index in range(size)]
        self._lock = threading.Lock()

    def start(self, timeout_s: float = 240.0) -> None:
        for worker in self.workers:
            worker.start()
        for worker in self.workers:
            if not worker.wait_ready(timeout_s):
                raise RuntimeError(f"worker {worker.index} did not become ready")

    def acquire(self) -> Worker | None:
        with self._lock:
            for worker in self.workers:
                if not worker.busy and worker.process.is_alive() and worker.ready:
                    worker.busy = True
                    return worker
        return None

    def release(self, worker: Worker) -> None:
        try:
            worker.send({"cmd": "stop"})
            worker.drain_until_stopped()
        finally:
            with self._lock:
                worker.busy = False

    def stop(self) -> None:
        for worker in self.workers:
            worker.stop()

    @property
    def ready_count(self) -> int:
        return sum(1 for worker in self.workers if worker.ready and worker.process.is_alive())

    @property
    def size(self) -> int:
        return len(self.workers)

    @property
    def vram_bytes(self) -> int:
        return sum(int(worker.info.get("vramBytes", 0)) for worker in self.workers)


# ---------------------------------------------------------------------------
# Лимиты и метрики
# ---------------------------------------------------------------------------
class SessionRegistry:
    def __init__(self, max_sessions: int, max_per_consumer: int):
        self.max_sessions = max_sessions
        self.max_per_consumer = max_per_consumer
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}

    @property
    def total(self) -> int:
        return sum(self._counts.values())

    def try_acquire(self, consumer_id: str) -> bool:
        with self._lock:
            if self.total >= self.max_sessions:
                return False
            if self._counts.get(consumer_id, 0) >= self.max_per_consumer:
                return False
            self._counts[consumer_id] = self._counts.get(consumer_id, 0) + 1
            return True

    def release(self, consumer_id: str) -> None:
        with self._lock:
            current = self._counts.get(consumer_id, 0)
            if current <= 1:
                self._counts.pop(consumer_id, None)
            else:
                self._counts[consumer_id] = current - 1

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)


class Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self.sessions_total = 0
        self.rejected: dict[str, int] = {}
        self.first_partial_sum = 0.0
        self.first_partial_count = 0
        self.finalize_sum = 0.0
        self.finalize_count = 0

    def session_started(self) -> None:
        with self._lock:
            self.sessions_total += 1

    def rejected_inc(self, reason: str) -> None:
        with self._lock:
            self.rejected[reason] = self.rejected.get(reason, 0) + 1

    def observe_first_partial(self, ms: float) -> None:
        with self._lock:
            self.first_partial_sum += ms
            self.first_partial_count += 1

    def observe_finalize(self, ms: float) -> None:
        with self._lock:
            self.finalize_sum += ms
            self.finalize_count += 1

    def render(self, registry: SessionRegistry, pool: WorkerPool) -> str:
        with self._lock:
            lines = [
                "# HELP streaming_asr_active_sessions Активные WS-сессии.",
                "# TYPE streaming_asr_active_sessions gauge",
                f"streaming_asr_active_sessions {registry.total}",
            ]
            for consumer, count in registry.snapshot().items():
                lines.append(
                    f'streaming_asr_active_sessions_by_consumer{{consumer="{consumer}"}} {count}'
                )
            lines += [
                "# TYPE streaming_asr_sessions_total counter",
                f"streaming_asr_sessions_total {self.sessions_total}",
                "# TYPE streaming_asr_rejected_total counter",
            ]
            for reason, count in self.rejected.items():
                lines.append(f'streaming_asr_rejected_total{{reason="{reason}"}} {count}')
            lines += [
                "# TYPE streaming_asr_first_partial_ms summary",
                f"streaming_asr_first_partial_ms_sum {self.first_partial_sum:.1f}",
                f"streaming_asr_first_partial_ms_count {self.first_partial_count}",
                "# TYPE streaming_asr_finalize_ms summary",
                f"streaming_asr_finalize_ms_sum {self.finalize_sum:.1f}",
                f"streaming_asr_finalize_ms_count {self.finalize_count}",
                "# TYPE streaming_asr_workers_ready gauge",
                f"streaming_asr_workers_ready {pool.ready_count}",
                "# TYPE streaming_asr_vram_bytes gauge",
                f"streaming_asr_vram_bytes {pool.vram_bytes}",
            ]
            return "\n".join(lines) + "\n"


registry = SessionRegistry(settings.max_sessions, settings.max_per_consumer)
metrics = Metrics()
pool: WorkerPool | None = None


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
def authenticate(websocket: WebSocket) -> str | None:
    token = websocket.query_params.get("token")
    if not token:
        header = websocket.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            token = header[7:].strip()
    if not settings.auth_token and not settings.consumers:
        # dev-режим: consumerId можно задать явно, чтобы тестировать лимиты
        return websocket.query_params.get("consumer") or "anonymous"
    if token and token in settings.consumers:
        return settings.consumers[token]
    if token and settings.auth_token and token == settings.auth_token:
        return "platform"
    return None


async def send_error(websocket: WebSocket, code: str, message: str, gen: int = 0) -> None:
    try:
        await websocket.send_json({
            "type": "error", "gen": gen, "code": code, "message": message,
        })
    except Exception:
        pass


# ---------------------------------------------------------------------------
# FastAPI
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool
    cfg = {
        "model": settings.model,
        "dtype": settings.dtype,
        "lookahead": settings.lookahead,
        "vad": asdict(settings.vad),
        "pause_gating": settings.pause_gating,
        "pre_roll_ms": settings.vad.pre_roll_ms,
        "idle_reset_ms": settings.idle_reset_ms,
    }
    candidate = WorkerPool(settings.workers, cfg)
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, candidate.start)
    pool = candidate
    _emit_log(
        "server.ready", model=settings.model, dtype=settings.dtype,
        lookahead=settings.lookahead, workers=settings.workers, monoMs=now_ms(),
    )
    try:
        yield
    finally:
        await loop.run_in_executor(None, candidate.stop)
        pool = None


app = FastAPI(title="streaming-asr", lifespan=lifespan)


@app.get("/health")
def health():
    ready = pool.ready_count if pool else 0
    size = pool.size if pool else settings.workers
    status = "ok" if pool is not None and ready == size else "degraded"
    payload = {
        "status": status,
        "engine": "transformers",
        "model": settings.model,
        "workers": size,
        "workersReady": ready,
        "activeSessions": registry.total,
        "vramBytes": pool.vram_bytes if pool else 0,
    }
    return JSONResponse(payload, status_code=200 if status == "ok" else 503)


@app.get("/metrics")
def metrics_endpoint():
    if pool is None:
        return PlainTextResponse("", status_code=503)
    return PlainTextResponse(metrics.render(registry, pool))


@app.websocket("/v1/stream")
async def stream(websocket: WebSocket):
    await websocket.accept()
    cid = jsonlog.normalize_id(websocket.headers.get("x-correlation-id"))
    remote = _remote_addr(websocket)
    consumer_id = authenticate(websocket)
    if consumer_id is None:
        metrics.rejected_inc("unauthorized")
        _emit_log(
            "session.reject", "WARNING", cid=cid, consumerId=None, reason="unauthorized",
            remote=remote, monoMs=now_ms(),
        )
        await send_error(websocket, "ASR_UNAUTHORIZED", "invalid token")
        await websocket.close(code=1008)
        return

    try:
        sample_rate = int(websocket.query_params.get("sampleRate", SAMPLE_RATE))
    except ValueError:
        sample_rate = 0
    if sample_rate != SAMPLE_RATE:
        metrics.rejected_inc("bad_format")
        _emit_log(
            "session.reject", "WARNING", cid=cid, consumerId=consumer_id, reason="bad_format",
            remote=remote, monoMs=now_ms(),
        )
        await send_error(websocket, "ASR_BAD_FORMAT", "sampleRate must be 16000")
        await websocket.close(code=1003)
        return

    if not registry.try_acquire(consumer_id):
        metrics.rejected_inc("overloaded")
        _emit_log(
            "session.reject", "WARNING", cid=cid, consumerId=consumer_id, reason="overloaded",
            remote=remote, monoMs=now_ms(),
        )
        await send_error(websocket, "ASR_OVERLOADED", "session limit reached")
        await websocket.close(code=1013)
        return

    assert pool is not None
    worker = pool.acquire()
    if worker is None:
        registry.release(consumer_id)
        metrics.rejected_inc("overloaded")
        _emit_log(
            "session.reject", "WARNING", cid=cid, consumerId=consumer_id, reason="no_worker",
            remote=remote, monoMs=now_ms(),
        )
        await send_error(websocket, "ASR_OVERLOADED", "no free worker")
        await websocket.close(code=1013)
        return

    language = normalize_language(websocket.query_params.get("language", "auto"))
    metrics.session_started()
    opened_mono = now_ms()
    gen = 1
    stats = jsonlog.AudioStats()
    close_info: dict[str, Any] = {"reason": None, "code": None}
    _emit_log(
        "session.open", cid=cid, consumerId=consumer_id, worker=worker.index,
        language=language, remote=remote, monoMs=opened_mono,
    )
    stop_event = asyncio.Event()

    def log_audio_summary(mono_ms: int) -> None:
        jsonlog.emit(log, jsonlog.audio_summary_record(
            cid=cid, consumer_id=consumer_id, worker=worker.index, gen=gen,
            stats=stats, mono_ms=mono_ms,
        ))

    async def pump_worker() -> None:
        loop = asyncio.get_running_loop()
        speech_started: float | None = None
        speech_ended_at: dict[Any, float] = {}
        first_partial_seen = False
        last_backpressure_log = 0
        while not stop_event.is_set():
            try:
                got = await loop.run_in_executor(None, worker.evt_parent.poll, 0.5)
            except Exception:
                close_info["reason"] = "worker.pipe"
                await send_error(websocket, "ASR_INTERNAL", "worker pipe failed", gen)
                stop_event.set()
                return
            if not got:
                if not worker.process.is_alive():
                    close_info["reason"] = "worker.exited"
                    await send_error(websocket, "ASR_INTERNAL", "worker exited", gen)
                    stop_event.set()
                    return
                continue
            try:
                event = worker.evt_parent.recv()
            except (EOFError, OSError):
                close_info["reason"] = "worker.pipe"
                await send_error(websocket, "ASR_INTERNAL", "worker exited", gen)
                stop_event.set()
                return
            kind = event.get("type")
            if kind in ("worker.ready", "worker.error", "session.started", "session.stopped"):
                _emit_log(
                    "worker.internal", "DEBUG", worker=worker.index, cid=cid, type=kind,
                    monoMs=now_ms(),
                )
                if kind == "session.stopped":
                    stop_event.set()
                continue
            telemetry = event.pop("_telemetry", None)
            _log_worker_event(
                worker.index, event, cid=cid, consumer_id=consumer_id,
                session_language=language, telemetry=telemetry, gen=gen,
            )
            if kind == "speech.start":
                speech_started = time.monotonic()
                first_partial_seen = False
            elif kind == "partial" and speech_started is not None and not first_partial_seen:
                # speech.start приходит после min_speech_ms детекции; добавляем его,
                # чтобы метрика считалась от акустического начала речи.
                metrics.observe_first_partial(
                    (time.monotonic() - speech_started) * 1000 + settings.vad.min_speech_ms
                )
                first_partial_seen = True
            elif kind == "speech.end":
                speech_ended_at[event.get("utteranceId")] = time.monotonic()
            elif kind == "final":
                ended = speech_ended_at.pop(event.get("utteranceId"), None)
                if ended is not None:
                    metrics.observe_finalize((time.monotonic() - ended) * 1000)
            if telemetry:
                backlog = telemetry.get("backlogMs")
                if isinstance(backlog, (int, float)) and backlog >= settings.backpressure_ms:
                    mono = now_ms()
                    if mono - last_backpressure_log >= 1000:
                        _emit_log(
                            "backpressure", "WARNING", cid=cid, consumerId=consumer_id,
                            worker=worker.index, gen=gen, turnId=event.get("turnId"),
                            backlogMs=backlog, processedMs=telemetry.get("processedMs"),
                            engineQueueChunks=telemetry.get("engineQueueChunks"),
                            monoMs=mono,
                        )
                        last_backpressure_log = mono
            try:
                await websocket.send_json(event)
            except Exception:
                close_info["reason"] = "client.disconnect"
                stop_event.set()
                return
            if kind == "error":
                close_info["reason"] = "worker.error"
                stop_event.set()
                return

    async def pump_client() -> None:
        nonlocal gen, language
        while not stop_event.is_set():
            try:
                message = await websocket.receive()
            except Exception:
                close_info["reason"] = "client.disconnect"
                stop_event.set()
                return
            if message.get("type") == "websocket.disconnect":
                close_info["reason"] = "client.disconnect"
                close_info["code"] = message.get("code")
                stop_event.set()
                return
            pcm = message.get("bytes")
            if pcm is not None:
                if len(pcm) % 2 or len(pcm) > MAX_FRAME_BYTES:
                    reason = "odd_size" if len(pcm) % 2 else "too_large"
                    _emit_log(
                        "audio.drop", "WARNING", cid=cid, consumerId=consumer_id,
                        worker=worker.index, gen=gen, bytes=len(pcm), reason=reason,
                        frames=stats.frames, totalBytes=stats.bytes, monoMs=now_ms(),
                    )
                    await send_error(websocket, "ASR_BAD_FORMAT",
                                     "PCM16LE frame must be <=1s and even-sized", gen)
                    continue
                mono = now_ms()
                gap = stats.on_frame(len(pcm), mono)
                if gap is not None and gap > settings.audio_gap_ms:
                    _emit_log(
                        "audio.gap", "WARNING", cid=cid, consumerId=consumer_id,
                        worker=worker.index, gen=gen, gapMs=gap, frames=stats.frames,
                        bytes=stats.bytes, monoMs=mono,
                    )
                send_start = time.monotonic()
                worker.send({"cmd": "audio", "pcm": pcm})
                send_ms = (time.monotonic() - send_start) * 1000.0
                if send_ms >= settings.send_backpressure_ms:
                    _emit_log(
                        "backpressure", "WARNING", cid=cid, consumerId=consumer_id,
                        worker=worker.index, gen=gen, sendMs=round(send_ms, 1),
                        frames=stats.frames, bytes=len(pcm), monoMs=now_ms(),
                    )
                continue
            text = message.get("text")
            if text is None:
                continue
            try:
                control = json.loads(text)
            except json.JSONDecodeError:
                await send_error(websocket, "ASR_BAD_FORMAT", "invalid JSON", gen)
                continue
            kind = control.get("type")
            if kind == "flush":
                _emit_log(
                    "client.flush", cid=cid, consumerId=consumer_id, worker=worker.index,
                    gen=gen, monoMs=now_ms(),
                )
                log_audio_summary(now_ms())
                worker.send({"cmd": "flush"})
            elif kind == "reset":
                gen = int(control.get("gen", gen + 1))
                if "language" in control:
                    language = normalize_language(control.get("language"))
                _emit_log(
                    "client.reset", cid=cid, consumerId=consumer_id, worker=worker.index,
                    gen=gen, language=language, monoMs=now_ms(),
                )
                worker.send({"cmd": "reset", "gen": gen, "language": language, "cid": cid})

    worker.send({"cmd": "start", "language": language, "gen": 1, "cid": cid})
    await websocket.send_json({
        "type": "ready", "gen": 1, "engine": "transformers",
        "model": settings.model, "sampleRate": SAMPLE_RATE,
    })
    _emit_log(
        "session.ready", cid=cid, consumerId=consumer_id, worker=worker.index,
        gen=1, language=language, model=settings.model, monoMs=now_ms(),
    )

    tasks = [asyncio.create_task(pump_client()), asyncio.create_task(pump_worker())]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in pending:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        for task in done:
            try:
                task.result()
            except Exception:
                if close_info["reason"] is None:
                    close_info["reason"] = "internal"
    finally:
        stop_event.set()
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(None, pool.release, worker)
        finally:
            registry.release(consumer_id)
        closed_mono = now_ms()
        log_audio_summary(closed_mono)
        summary = stats.summary(closed_mono)
        _emit_log(
            "session.close", cid=cid, consumerId=consumer_id, worker=worker.index,
            gen=gen, monoMs=closed_mono, durationMs=closed_mono - opened_mono,
            reason=close_info.get("reason") or "unknown",
            closeCode=close_info.get("code"),
            frames=summary["frames"], bytes=summary["bytes"],
            maxGapMs=summary["maxGapMs"], lastFrameAgoMs=summary["lastFrameAgoMs"],
        )
        try:
            await websocket.close()
        except Exception:
            pass
