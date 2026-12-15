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
import sys
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from typing import Any

from fastapi import FastAPI, WebSocket
from fastapi.responses import JSONResponse, PlainTextResponse

from asr import DEFAULT_MODEL, normalize_language
from vad import VadConfig

log = logging.getLogger("streaming-asr")


def _configure_logging() -> None:
    """Настроить handler для логов сервиса и воркеров (uvicorn root не трогает)."""
    level_name = os.getenv("STREAMING_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    if not any(getattr(h, "_streaming_asr", False) for h in log.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler._streaming_asr = True  # type: ignore[attr-defined]
        handler.setFormatter(logging.Formatter(
            "%(asctime)s.%(msecs)03d %(levelname)s [%(processName)s] %(message)s",
            "%Y-%m-%d %H:%M:%S",
        ))
        log.addHandler(handler)
    log.setLevel(level)
    log.propagate = False


_configure_logging()
SAMPLE_RATE = 16_000
MAX_FRAME_BYTES = SAMPLE_RATE * 2  # 1 с PCM16 — защита от гигантских фреймов


def _load_consumers() -> dict[str, str]:
    try:
        value = json.loads(os.getenv("STREAMING_CONSUMERS", "{}"))
        return value if isinstance(value, dict) else {}
    except json.JSONDecodeError:
        log.warning("STREAMING_CONSUMERS is not valid JSON; auth map is empty")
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
    consumers: dict[str, str] = field(default_factory=lambda: _load_consumers())
    vad: VadConfig = field(default_factory=lambda: VadConfig(
        threshold=float(os.getenv("VAD_THRESHOLD", "0.5")),
        min_speech_ms=int(os.getenv("VAD_MIN_SPEECH_MS", "150")),
        min_silence_ms=int(os.getenv("VAD_MIN_SILENCE_MS", "500")),
        speech_pad_ms=int(os.getenv("VAD_SPEECH_PAD_MS", "100")),
        pre_roll_ms=int(os.getenv("VAD_PRE_ROLL_MS", "500")),
    ))


settings = Settings()


def _log_worker_event(worker_index: int, event: dict[str, Any]) -> None:
    """Пишем каждое событие воркера с таймстемпом для привязки к моменту речи."""
    payload = dict(event)
    if not settings.log_text and isinstance(payload.get("text"), str):
        payload["text"] = f"<{len(payload['text'])} chars>"
    level = logging.INFO
    if payload.get("type") == "error":
        level = logging.ERROR
    elif payload.get("type") in ("partial",):
        level = logging.DEBUG if not settings.log_text else logging.INFO
    log.log(
        level,
        "event worker=%s %s",
        worker_index,
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
    )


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
def _worker_main(cmd_conn, evt_conn, cfg: dict[str, Any]) -> None:
    try:
        from asr import SessionStateMachine, TransformersAsrEngine
        from vad import EndpointingVad, SileroVadProbability

        engine = TransformersAsrEngine(
            model_id=cfg["model"], dtype=cfg["dtype"], lookahead=cfg["lookahead"]
        )
        engine.load()
        probability = SileroVadProbability()
        log.info(
            "worker ready model=%s vram=%s lookahead_ms=%s",
            cfg["model"], engine.vram_bytes, engine.lookahead_ms,
        )
        evt_conn.send({
            "type": "worker.ready",
            "model": cfg["model"],
            "vramBytes": engine.vram_bytes,
            "lookaheadMs": engine.lookahead_ms,
        })
    except BaseException as exc:  # noqa: BLE001 - сообщаем родителю и выходим
        try:
            evt_conn.send({"type": "worker.error", "message": str(exc)})
        except Exception:
            pass
        return

    state: SessionStateMachine | None = None
    try:
        while True:
            try:
                msg = cmd_conn.recv()
            except (EOFError, OSError):
                break
            command = msg.get("cmd")
            try:
                if command == "start":
                    language = normalize_language(msg.get("language", "auto"))
                    vad = EndpointingVad(probability, VadConfig(**cfg["vad"]))
                    engine.start(language)
                    state = SessionStateMachine(engine, vad, gen=int(msg.get("gen", 1)))
                    log.info("worker command start gen=%s language=%s", msg.get("gen", 1), language)
                    evt_conn.send({"type": "session.started"})
                elif command == "audio" and state is not None:
                    for event in state.on_audio(pcm16_to_float(msg["pcm"]), now_ms()):
                        evt_conn.send(event)
                    engine.ensure_healthy()
                elif command == "flush" and state is not None:
                    log.info("worker command flush gen=%s", state.gen)
                    for event in state.on_flush(now_ms()):
                        evt_conn.send(event)
                    engine.ensure_healthy()
                elif command == "reset":
                    gen = int(msg.get("gen", 1))
                    language = normalize_language(msg.get("language", "auto"))
                    log.info("worker command reset gen=%s language=%s", gen, language)
                    if state is None:
                        vad = EndpointingVad(probability, VadConfig(**cfg["vad"]))
                        engine.start(language)
                        state = SessionStateMachine(engine, vad, gen=gen)
                        evt_conn.send({
                            "type": "ready", "gen": gen, "engine": "transformers",
                            "model": cfg["model"], "sampleRate": 16000,
                        })
                    else:
                        for event in state.on_reset(gen, language):
                            evt_conn.send(event)
                elif command == "stop":
                    log.info("worker command stop gen=%s",
                             getattr(state, "gen", None) if state is not None else None)
                    if state is not None:
                        state.on_close()
                        state = None
                    evt_conn.send({"type": "session.stopped"})
                elif command == "shutdown":
                    log.info("worker command shutdown")
                    if state is not None:
                        state.on_close()
                        state = None
                    break
            except BaseException as exc:  # noqa: BLE001 - не роняем воркер
                log.exception("worker command failed: %s", command)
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
            target=_worker_main, args=(cmd_child, evt_child, cfg), daemon=True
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
                    log.error("worker %s failed to load: %s", self.index, message.get("message"))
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
    }
    candidate = WorkerPool(settings.workers, cfg)
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, candidate.start)
    pool = candidate
    log.info(
        "streaming-asr ready: model=%s dtype=%s lookahead=%s workers=%s",
        settings.model, settings.dtype, settings.lookahead, settings.workers,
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
    consumer_id = authenticate(websocket)
    if consumer_id is None:
        metrics.rejected_inc("unauthorized")
        await send_error(websocket, "ASR_UNAUTHORIZED", "invalid token")
        await websocket.close(code=1008)
        return

    try:
        sample_rate = int(websocket.query_params.get("sampleRate", SAMPLE_RATE))
    except ValueError:
        sample_rate = 0
    if sample_rate != SAMPLE_RATE:
        metrics.rejected_inc("bad_format")
        await send_error(websocket, "ASR_BAD_FORMAT", "sampleRate must be 16000")
        await websocket.close(code=1003)
        return

    if not registry.try_acquire(consumer_id):
        metrics.rejected_inc("overloaded")
        await send_error(websocket, "ASR_OVERLOADED", "session limit reached")
        await websocket.close(code=1013)
        return

    assert pool is not None
    worker = pool.acquire()
    if worker is None:
        registry.release(consumer_id)
        metrics.rejected_inc("overloaded")
        await send_error(websocket, "ASR_OVERLOADED", "no free worker")
        await websocket.close(code=1013)
        return

    language = normalize_language(websocket.query_params.get("language", "auto"))
    metrics.session_started()
    log.info("session start consumer=%s language=%s worker=%s",
             consumer_id, language, worker.index)
    stop_event = asyncio.Event()

    async def pump_worker() -> None:
        loop = asyncio.get_running_loop()
        speech_started: float | None = None
        speech_ended: float | None = None
        first_partial_seen = False
        while not stop_event.is_set():
            try:
                got = await loop.run_in_executor(None, worker.evt_parent.poll, 0.5)
            except Exception:
                await send_error(websocket, "ASR_INTERNAL", "worker pipe failed")
                stop_event.set()
                return
            if not got:
                if not worker.process.is_alive():
                    await send_error(websocket, "ASR_INTERNAL", "worker exited")
                    stop_event.set()
                    return
                continue
            try:
                event = worker.evt_parent.recv()
            except (EOFError, OSError):
                await send_error(websocket, "ASR_INTERNAL", "worker exited")
                stop_event.set()
                return
            kind = event.get("type")
            if kind in ("worker.ready", "worker.error", "session.started", "session.stopped"):
                log.debug("worker internal event worker=%s %s", worker.index, event)
                if kind == "session.stopped":
                    stop_event.set()
                continue
            _log_worker_event(worker.index, event)
            if kind == "speech.start":
                speech_started = time.monotonic()
                speech_ended = None
                first_partial_seen = False
            elif kind == "partial" and speech_started is not None and not first_partial_seen:
                # speech.start приходит после min_speech_ms детекции; добавляем его,
                # чтобы метрика считалась от акустического начала речи.
                metrics.observe_first_partial(
                    (time.monotonic() - speech_started) * 1000 + settings.vad.min_speech_ms
                )
                first_partial_seen = True
            elif kind == "speech.end":
                speech_ended = time.monotonic()
            elif kind == "final" and speech_ended is not None:
                metrics.observe_finalize((time.monotonic() - speech_ended) * 1000)
                speech_ended = None
            try:
                await websocket.send_json(event)
            except Exception:
                stop_event.set()
                return
            if kind == "error":
                stop_event.set()
                return

    async def pump_client() -> None:
        gen = 1
        while not stop_event.is_set():
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                stop_event.set()
                return
            pcm = message.get("bytes")
            if pcm is not None:
                if len(pcm) % 2 or len(pcm) > MAX_FRAME_BYTES:
                    await send_error(websocket, "ASR_BAD_FORMAT",
                                     "PCM16LE frame must be <=1s and even-sized", gen)
                    continue
                worker.send({"cmd": "audio", "pcm": pcm})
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
                log.info("client command flush gen=%s", gen)
                worker.send({"cmd": "flush"})
            elif kind == "reset":
                gen = int(control.get("gen", gen + 1))
                if "language" in control:
                    language = normalize_language(control.get("language"))
                log.info("client command reset gen=%s language=%s", gen, language)
                worker.send({"cmd": "reset", "gen": gen, "language": language})

    worker.send({"cmd": "start", "language": language, "gen": 1})
    await websocket.send_json({
        "type": "ready", "gen": 1, "engine": "transformers",
        "model": settings.model, "sampleRate": SAMPLE_RATE,
    })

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
                pass
    finally:
        stop_event.set()
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, pool.release, worker)
        registry.release(consumer_id)
        log.info("session end consumer=%s worker=%s", consumer_id, worker.index)
        try:
            await websocket.close()
        except Exception:
            pass
