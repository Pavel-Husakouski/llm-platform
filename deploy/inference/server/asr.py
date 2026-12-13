"""Streaming ASR: Nemotron через transformers + per-session state machine.

Реальный движок грузит `nvidia/nemotron-3.5-asr-streaming-0.6b` лениво через
`AutoModelForRNNT`/`AutoProcessor` и подаёт аудио в `model.generate` генератором
чанков (cache-aware streaming). Текст декодируется по всему префиксу token ids:
per-token `TextIteratorStreamer` теряет пробелы.

Чистая логика сессии (`SessionStateMachine`) не зависит от torch и тестируется
с фейковым движком.
"""
from __future__ import annotations

import queue
import re
import threading
import time
import logging
from dataclasses import dataclass
from typing import Protocol, Sequence

from vad import EndpointingVad, SpeechEnd, SpeechStart

log = logging.getLogger("streaming-asr")

SAMPLE_RATE = 16_000
DEFAULT_MODEL = "nvidia/nemotron-3.5-asr-streaming-0.6b"
_LANG_TAG = re.compile(r"<([a-z]{2}-[A-Z]{2})>")

_LOCALES = {
    "ru": "ru-RU", "en": "en-US", "de": "de-DE", "fr": "fr-FR", "es": "es-ES",
    "it": "it-IT", "pt": "pt-BR", "uk": "uk-UA", "pl": "pl-PL", "nl": "nl-NL",
    "cs": "cs-CZ", "da": "da-DK", "fi": "fi-FI", "sv": "sv-SE", "tr": "tr-TR",
}


def normalize_language(language: str | None) -> str:
    value = (language or "auto").strip()
    if value.lower() == "auto":
        return "auto"
    return _LOCALES.get(value.lower(), value)


class StreamingAsrEngine(Protocol):
    @property
    def ids(self) -> list[int]: ...
    @property
    def text(self) -> str: ...
    @property
    def language(self) -> str | None: ...
    def start(self, language: str) -> None: ...
    def feed(self, samples: Sequence[float]) -> None: ...
    def decode_from(self, token_index: int) -> str: ...
    def close(self) -> None: ...
    def reset(self, language: str | None = None) -> None: ...


class _PrefixDecoderBase:
    """Декодирует весь префикс token ids, а не отдельные токены."""

    def __init__(self, tokenizer):
        self.tokenizer = tokenizer
        self.ids: list[int] = []
        self._text = ""
        self._lock = threading.Lock()

    def put(self, value) -> None:
        if hasattr(value, "reshape"):
            ids = value.reshape(-1).tolist()
        else:
            ids = list(value)
        with self._lock:
            self.ids.extend(ids)
            self._text = self.tokenizer.decode(self.ids, skip_special_tokens=True)

    def end(self) -> None:
        pass

    @property
    def text(self) -> str:
        with self._lock:
            return self._text

    def snapshot_ids(self) -> list[int]:
        with self._lock:
            return list(self.ids)


try:  # pragma: no cover - зависит от образа
    from transformers.generation.streamers import BaseStreamer

    class PrefixDecoder(_PrefixDecoderBase, BaseStreamer):
        pass


    _HAS_TRANSFORMERS = True
except ImportError:  # локальные unit-тесты без transformers
    class PrefixDecoder(_PrefixDecoderBase):
        pass


    _HAS_TRANSFORMERS = False


class TransformersAsrEngine:
    """Один экземпляр на процесс-воркер; один активный стрим за раз."""

    def __init__(
        self,
        model_id: str = DEFAULT_MODEL,
        dtype: str = "fp16",
        lookahead: int = 6,
        device: str = "cuda",
    ):
        if not _HAS_TRANSFORMERS:
            raise RuntimeError("transformers/torch не установлены")
        self.model_id = model_id
        self.dtype_name = dtype
        self.lookahead = lookahead
        self.device = device
        self._processor = None
        self._model = None
        self._torch = None
        self._decoder: PrefixDecoder | None = None
        self._in_q: queue.Queue = queue.Queue()
        self._done = threading.Event()
        self._thread: threading.Thread | None = None
        self._error: BaseException | None = None
        self._language = "auto"
        self._buf: list[float] = []
        self._eof = False
        self._padded = False

    # -- загрузка ---------------------------------------------------------
    def _load(self) -> None:
        import torch
        from transformers import AutoModelForRNNT, AutoProcessor

        self._torch = torch
        self._processor = AutoProcessor.from_pretrained(self.model_id)
        self._processor.set_num_lookahead_tokens(self.lookahead)
        dtypes = {"fp32": torch.float32, "fp16": torch.float16, "bf16": torch.bfloat16}
        dtype = dtypes[self.dtype_name]
        self._model = (
            AutoModelForRNNT.from_pretrained(self.model_id, dtype=dtype)
            .to(self.device)
            .eval()
        )

    @property
    def lookahead_ms(self) -> int:
        return int(self._processor.streaming_latency_ms) if self._processor else 0

    def load(self) -> None:
        """Загрузить модель заранее (воркер делает это на старте)."""
        if self._model is None:
            self._load()

    @property
    def vram_bytes(self) -> int:
        if self._torch is None or not self._torch.cuda.is_available():
            return 0
        allocated = self._torch.cuda.max_memory_allocated()
        return int(allocated) if isinstance(allocated, int) else int(allocated.item())

    # -- сессия -----------------------------------------------------------
    def start(self, language: str) -> None:
        if self._model is None:
            self._load()
        self._language = normalize_language(language)
        self._in_q = queue.Queue()
        self._done = threading.Event()
        self._error = None
        self._buf = []
        self._eof = False
        self._padded = False
        self._decoder = PrefixDecoder(self._processor.tokenizer)  # type: ignore[arg-type]
        self._thread = threading.Thread(target=self._run, name="asr-generate", daemon=True)
        self._thread.start()

    def feed(self, samples: Sequence[float]) -> None:
        if samples:
            self._in_q.put(list(samples))

    def close(self) -> None:
        self._in_q.put(None)
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None
        if self._error is not None:
            error, self._error = self._error, None
            raise RuntimeError(f"ASR generation failed: {error}") from error

    def reset(self, language: str | None = None) -> None:
        language = language or self._language
        self.close()
        self.start(language)

    # -- чтение чанков ----------------------------------------------------
    def _read_chunk(self, first: bool):
        assert self._processor is not None
        need = (
            self._processor.num_samples_first_audio_chunk
            if first
            else self._processor.num_samples_per_audio_chunk
        )
        while len(self._buf) < need:
            if self._eof:
                if not self._buf or self._padded:
                    return None
                self._buf.extend([0.0] * (need - len(self._buf)))
                self._padded = True
                break
            item = self._in_q.get()
            if item is None:
                self._eof = True
                continue
            self._buf.extend(item)
        chunk, self._buf = self._buf[:need], self._buf[need:]
        return chunk

    def _run(self) -> None:
        try:
            import numpy as np

            assert self._processor is not None and self._model is not None
            first_chunk = self._read_chunk(first=True)
            if first_chunk is None:
                return
            first_chunk = np.asarray(first_chunk, dtype=np.float32)
            first_inputs = self._processor(
                first_chunk,
                sampling_rate=SAMPLE_RATE,
                is_streaming=True,
                is_first_audio_chunk=True,
                language=self._language,
                return_tensors="pt",
            ).to(self._model.device, dtype=self._model.dtype)

            def input_features_generator():
                yield first_inputs.input_features[
                    :, : self._processor.num_mel_frames_first_audio_chunk, :
                ]
                while True:
                    chunk = self._read_chunk(first=False)
                    if chunk is None:
                        break
                    chunk = np.asarray(chunk, dtype=np.float32)
                    inputs = self._processor(
                        chunk,
                        sampling_rate=SAMPLE_RATE,
                        is_streaming=True,
                        is_first_audio_chunk=False,
                        language=self._language,
                        return_tensors="pt",
                    ).to(self._model.device, dtype=self._model.dtype)
                    yield inputs.input_features

            kwargs = {
                **first_inputs,
                "input_features": input_features_generator(),
                "streamer": self._decoder,
            }
            self._model.generate(**kwargs)
        except BaseException as exc:  # noqa: BLE001 - пробрасываем в close()
            self._error = exc
        finally:
            self._done.set()

    # -- чтение результата ------------------------------------------------
    @property
    def ids(self) -> list[int]:
        return self._decoder.snapshot_ids() if self._decoder else []

    @property
    def text(self) -> str:
        return self._decoder.text if self._decoder else ""

    def decode_from(self, token_index: int) -> str:
        if self._decoder is None or self._processor is None:
            return ""
        ids = self._decoder.snapshot_ids()[token_index:]
        return self._processor.tokenizer.decode(ids, skip_special_tokens=True).strip()

    @property
    def language(self) -> str | None:
        if self._decoder is None or self._processor is None:
            return None
        full = self._processor.tokenizer.decode(
            self._decoder.snapshot_ids(), skip_special_tokens=False
        )
        match = _LANG_TAG.search(full)
        return match.group(1) if match else None


@dataclass
class SessionConfig:
    # модель отдаёт последний токен после чанка с правым контекстом; 120 мс мало
    finalize_delay_ms: int = 350
    partial_interval_ms: int = 100
    min_utterance_ms: int = 250


class SessionStateMachine:
    """События `ready/speech.start/partial/final` поверх VAD + engine.

    В continuous-режиме движок не сбрасывается между фразами: границы фраз
    задаёт VAD, а текст фразы — срез token ids от `token_start`.
    """

    def __init__(self, engine: StreamingAsrEngine, vad: EndpointingVad,
                 gen: int = 1, config: SessionConfig | None = None):
        self.engine = engine
        self.vad = vad
        self.gen = gen
        self.cfg = config or SessionConfig()
        self.utterance_id = 0
        self.token_start = 0
        self.utterance_start_sample = 0
        self.utterance_end_sample = 0
        self.in_speech = False
        self.pending_final: tuple[int, int, bool] | None = None  # (at_ms, end_sample, forced)
        self.last_partial_at = 0
        self.last_partial_text = ""
        self.stream_samples = 0
        self.finalized_id = 0

    def on_audio(self, samples: Sequence[float], now_ms: int) -> list[dict]:
        events: list[dict] = []
        self.stream_samples += len(samples)
        self.engine.feed(samples)
        for event in self.vad.feed(samples):
            if isinstance(event, SpeechStart):
                # Если предыдущая фраза ещё ждёт finalize, новый speech.start не должен
                # съедать её final: сначала отдаём final, потом начинаем новую фразу.
                if self.pending_final is not None:
                    events.extend(self._finalize())
                self.in_speech = True
                self.utterance_id += 1
                self.token_start = len(self.engine.ids)
                self.utterance_start_sample = event.sample
                self.pending_final = None
                self.last_partial_text = ""
                events.append({
                    "type": "speech.start", "gen": self.gen,
                    "utteranceId": self.utterance_id,
                    "t": round(event.sample / SAMPLE_RATE, 3),
                })
            elif isinstance(event, SpeechEnd):
                self.in_speech = False
                self.utterance_end_sample = event.sample
                self.pending_final = (now_ms, event.sample, event.forced)
                events.append({
                    "type": "speech.end", "gen": self.gen,
                    "utteranceId": self.utterance_id,
                    "t": round(event.sample / SAMPLE_RATE, 3),
                })

        if self.in_speech and now_ms - self.last_partial_at >= self.cfg.partial_interval_ms:
            text = self.engine.decode_from(self.token_start)
            if text and text != self.last_partial_text:
                events.append({
                    "type": "partial", "gen": self.gen,
                    "utteranceId": self.utterance_id, "text": text,
                })
                self.last_partial_text = text
            self.last_partial_at = now_ms

        if self.pending_final is not None:
            at_ms, _, _ = self.pending_final
            if now_ms - at_ms >= self.cfg.finalize_delay_ms:
                events.extend(self._finalize())
        return events

    def on_flush(self, now_ms: int) -> list[dict]:
        if self.utterance_id == 0:
            return []
        if (self.pending_final is None and not self.in_speech
                and self.finalized_id == self.utterance_id):
            return []  # final этой фразы уже отправлен
        if not self.in_speech and self.pending_final is None and not self.engine.decode_from(self.token_start):
            return []
        end_sample = self.stream_samples if self.in_speech else self.utterance_end_sample
        self.pending_final = (now_ms - self.cfg.finalize_delay_ms, end_sample, False)
        return self._finalize()

    def on_reset(self, gen: int, language: str) -> list[dict]:
        self.engine.reset(language)
        self.vad.reset()
        self.gen = gen
        self.in_speech = False
        self.pending_final = None
        self.token_start = 0
        self.last_partial_text = ""
        self.last_partial_at = 0
        self.stream_samples = 0
        return [{
            "type": "ready", "gen": gen, "engine": "transformers",
            "model": getattr(self.engine, "model_id", "unknown"),
            "sampleRate": SAMPLE_RATE,
        }]

    def on_close(self) -> None:
        try:
            self.engine.close()
        except Exception:
            log.exception("ASR engine close failed")

    def _finalize(self) -> list[dict]:
        assert self.pending_final is not None
        _, end_sample, forced = self.pending_final
        self.pending_final = None
        text = self.engine.decode_from(self.token_start)
        duration_ms = (end_sample - self.utterance_start_sample) / (SAMPLE_RATE / 1000)
        if duration_ms < self.cfg.min_utterance_ms:
            text = ""
        event = {
            "type": "final", "gen": self.gen, "utteranceId": self.utterance_id,
            "text": text,
            "startMs": round(self.utterance_start_sample / (SAMPLE_RATE / 1000), 1),
            "endMs": round(end_sample / (SAMPLE_RATE / 1000), 1),
        }
        language = self.engine.language
        if language:
            event["language"] = language  # аддитивное поле, потребители могут игнорировать
        if forced:
            event["forced"] = True
        self.token_start = len(self.engine.ids)
        self.last_partial_text = ""
        self.in_speech = False
        self.finalized_id = self.utterance_id
        return [event]
