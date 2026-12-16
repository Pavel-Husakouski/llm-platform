"""Streaming ASR: Nemotron через transformers + per-session state machine.

Реальный движок грузит `nvidia/nemotron-3.5-asr-streaming-0.6b` лениво через
`AutoModelForRNNT`/`AutoProcessor` и подаёт аудио в `model.generate` генератором
чанков (cache-aware streaming). Текст декодируется по всему префиксу token ids:
per-token `TextIteratorStreamer` теряет пробелы.

Границы фраз задаются не моментом выдачи токена, а его аудио-временем: RNNT
отдаёт токены с задержкой lookahead, поэтому срез `len(ids)` на `speech.start`
ловит хвост предыдущей фразы. Для каждого токена берём сумму шагов `advance`
из `_step_durations` модели (encoder frame index) и переводим в сэмплы.

Чистая логика сессии (`SessionStateMachine`) не зависит от torch и тестируется
с фейковым движком.
"""
from __future__ import annotations

import logging
import queue
import re
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Protocol, Sequence

import jsonlog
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
    @property
    def processed_samples(self) -> int: ...
    @property
    def queue_chunks(self) -> int: ...
    def token_timeline(self) -> list[int | None] | None: ...
    def decode_indices(self, indices: Sequence[int], skip_special_tokens: bool = True) -> str: ...
    def languages_in(self, indices: Sequence[int]) -> str | None: ...
    def token_is_word(self, index: int) -> bool: ...
    def start(self, language: str) -> None: ...
    def feed(self, samples: Sequence[float]) -> None: ...
    def decode_from(self, token_index: int) -> str: ...
    def pad_flush(self) -> int: ...
    def close(self) -> None: ...
    def reset(self, language: str | None = None) -> None: ...


class _PrefixDecoderBase:
    """Декодирует весь префикс token ids, а не отдельные токены."""

    def __init__(self, tokenizer, on_end=None):
        self.tokenizer = tokenizer
        self.ids: list[int] = []
        self._text: str | None = None
        self._lock = threading.Lock()
        self._on_end = on_end

    def put(self, value) -> None:
        if hasattr(value, "reshape"):
            ids = value.reshape(-1).tolist()
        else:
            ids = list(value)
        with self._lock:
            self.ids.extend(ids)
            # Не декодируем весь префикс на каждом шаге: это O(n^2) и заметно
            # тормозит длинные сессии. Текст собирается лениво в `text`.
            self._text = None

    def end(self) -> None:
        if self._on_end is not None:
            self._on_end()

    @property
    def text(self) -> str:
        with self._lock:
            if self._text is None:
                self._text = self.tokenizer.decode(self.ids, skip_special_tokens=True)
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


class _GenerateSession:
    """Изолированное состояние одного запуска model.generate.

    Старый поток generate после reset/close не должен видеть очередь,
    буфер или декодер новой сессии — все они живут здесь, а не на движке.
    """

    def __init__(self, tokenizer):
        self.in_q: queue.Queue = queue.Queue()
        self.stop = threading.Event()
        self.buf: list[float] = []
        self.eof = False
        self.padded = False
        self.error: BaseException | None = None
        self.done = threading.Event()
        self.thread: threading.Thread | None = None
        self.durations: list[int] | None = None
        self.fed_samples = 0
        self.decoder = PrefixDecoder(tokenizer)

    def snapshot_ids(self) -> list[int]:
        return self.decoder.snapshot_ids()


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
        self._session: _GenerateSession | None = None
        self._language = "auto"
        self._samples_per_frame = 1280  # 8 (subsampling) * 160 (10 ms @ 16 kHz)
        self._chunk_samples = 9360  # num_samples_per_audio_chunk (lookahead=6)
        self._word_cache: dict[int, bool] = {}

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
        try:
            hop = int(self._processor.feature_extractor.hop_length)
            subs = int(self._model.config.encoder_config.subsampling_factor)
            self._samples_per_frame = hop * subs
        except Exception:
            pass
        try:
            self._chunk_samples = int(self._processor.num_samples_per_audio_chunk)
        except Exception:
            pass

    @property
    def lookahead_ms(self) -> int:
        return int(self._processor.streaming_latency_ms) if self._processor else 0

    @property
    def samples_per_frame(self) -> int:
        return self._samples_per_frame

    @property
    def frame_tolerance_samples(self) -> int:
        # VAD start может прийти на несколько мс позже реального начала слова;
        # допуск в один encoder frame не даёт слову уехать в предыдущую фразу.
        return self._samples_per_frame

    @property
    def flush_padding_samples(self) -> int:
        # Добить незавершённый чанк + дать модели lookahead, чтобы отдать хвост фразы.
        return 2 * self._chunk_samples + self.lookahead * self._samples_per_frame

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
    def _snapshot_durations(self, session: _GenerateSession) -> None:
        model = self._model
        if model is None:
            return
        durs = getattr(model, "_step_durations", None)
        if durs is None:
            return
        try:
            cached = session.durations
            if cached is None:
                cached = []
                session.durations = cached
            total = len(durs)
            if total < len(cached):
                cached.clear()  # generate перезапустился и сбросил список
            # Досчитываем только новые шаги: полный обход GPU-тензоров на каждый
            # processed_samples/token_timeline давал квадратичную деградацию.
            for index in range(len(cached), total):
                item = durs[index]
                if hasattr(item, "reshape"):
                    cached.append(int(item.reshape(-1).tolist()[0]))
                else:
                    cached.append(int(item))
        except Exception:
            pass

    def _read_durations(self, session: _GenerateSession | None) -> list[int] | None:
        if session is None:
            return None
        self._snapshot_durations(session)
        return session.durations

    def start(self, language: str) -> None:
        if self._model is None:
            self._load()
        if self._session is not None:
            # Закрываем старую сессию до старта новой.
            try:
                self.close()
            except RuntimeError:
                pass
        self._language = normalize_language(language)
        session = _GenerateSession(self._processor.tokenizer)  # type: ignore[union-attr]
        session.decoder = PrefixDecoder(
            self._processor.tokenizer,  # type: ignore[union-attr]
            on_end=lambda s=session: self._snapshot_durations(s),
        )
        self._session = session
        session.thread = threading.Thread(
            target=self._run, args=(session, self._language),
            name="asr-generate", daemon=True,
        )
        session.thread.start()

    def feed(self, samples: Sequence[float]) -> None:
        session = self._session
        if session is not None and samples:
            session.in_q.put(list(samples))
            session.fed_samples += len(samples)

    def pad_flush(self) -> int:
        session = self._session
        if session is None:
            return 0
        pad = self.flush_padding_samples
        if pad <= 0:
            return 0
        session.in_q.put([0.0] * pad)
        session.fed_samples += pad
        return pad

    def close(self) -> None:
        session, self._session = self._session, None
        if session is None:
            return
        session.stop.set()
        session.in_q.put(None)
        if session.thread is not None:
            session.thread.join(timeout=10)
        self._snapshot_durations(session)
        error = session.error
        session.error = None
        if error is not None:
            raise RuntimeError(f"ASR generation failed: {error}") from error

    def reset(self, language: str | None = None) -> None:
        language = language or self._language
        self.close()
        self.start(language)

    def ensure_healthy(self) -> None:
        session = self._session
        if session is None:
            return
        if session.error is not None:
            raise RuntimeError(f"ASR generation failed: {session.error}")
        if session.thread is not None and not session.thread.is_alive() and not session.stop.is_set():
            raise RuntimeError("ASR generation stopped unexpectedly")

    # -- чтение чанков ----------------------------------------------------
    def _read_chunk(self, session: _GenerateSession, first: bool):
        assert self._processor is not None
        need = (
            self._processor.num_samples_first_audio_chunk
            if first
            else self._processor.num_samples_per_audio_chunk
        )
        while len(session.buf) < need:
            if session.stop.is_set():
                return None
            if session.eof:
                if not session.buf or session.padded:
                    return None
                session.buf.extend([0.0] * (need - len(session.buf)))
                session.padded = True
                break
            item = session.in_q.get()
            if item is None:
                session.eof = True
                continue
            session.buf.extend(item)
        chunk, session.buf = session.buf[:need], session.buf[need:]
        return chunk

    def _run(self, session: _GenerateSession, language: str) -> None:
        try:
            import numpy as np

            assert self._processor is not None and self._model is not None
            first_chunk = self._read_chunk(session, first=True)
            if first_chunk is None:
                return
            first_chunk = np.asarray(first_chunk, dtype=np.float32)
            first_inputs = self._processor(
                first_chunk,
                sampling_rate=SAMPLE_RATE,
                is_streaming=True,
                is_first_audio_chunk=True,
                language=language,
                return_tensors="pt",
            ).to(self._model.device, dtype=self._model.dtype)

            def input_features_generator():
                yield first_inputs.input_features[
                    :, : self._processor.num_mel_frames_first_audio_chunk, :
                ]
                while True:
                    chunk = self._read_chunk(session, first=False)
                    if chunk is None:
                        break
                    chunk = np.asarray(chunk, dtype=np.float32)
                    inputs = self._processor(
                        chunk,
                        sampling_rate=SAMPLE_RATE,
                        is_streaming=True,
                        is_first_audio_chunk=False,
                        language=language,
                        return_tensors="pt",
                    ).to(self._model.device, dtype=self._model.dtype)
                    yield inputs.input_features

            kwargs = {
                **first_inputs,
                "input_features": input_features_generator(),
                "streamer": session.decoder,
            }
            self._model.generate(**kwargs)
        except BaseException as exc:  # noqa: BLE001 - пробрасываем через ensure_healthy/close
            session.error = exc
        finally:
            self._snapshot_durations(session)
            session.done.set()

    # -- чтение результата ------------------------------------------------
    @property
    def ids(self) -> list[int]:
        session = self._session
        return session.snapshot_ids() if session else []

    @property
    def text(self) -> str:
        session = self._session
        return session.decoder.text if session else ""

    def decode_from(self, token_index: int) -> str:
        if self._processor is None:
            return ""
        ids = self.ids[token_index:]
        return self._processor.tokenizer.decode(ids, skip_special_tokens=True).strip()

    def decode_indices(
        self, indices: Sequence[int], skip_special_tokens: bool = True,
    ) -> str:
        if self._processor is None:
            return ""
        ids = self.ids
        token_ids = [ids[i] for i in indices if 0 <= i < len(ids)]
        if not token_ids:
            return ""
        return self._processor.tokenizer.decode(
            token_ids, skip_special_tokens=skip_special_tokens
        ).strip()

    def languages_in(self, indices: Sequence[int]) -> str | None:
        if self._processor is None:
            return None
        ids = self.ids
        token_ids = [ids[i] for i in indices if 0 <= i < len(ids)]
        if not token_ids:
            return None
        full = self._processor.tokenizer.decode(token_ids, skip_special_tokens=False)
        tags = _LANG_TAG.findall(full)
        return tags[-1] if tags else None

    def token_is_word(self, index: int) -> bool:
        ids = self.ids
        if not (0 <= index < len(ids)) or self._processor is None:
            return False
        token_id = ids[index]
        cached = self._word_cache.get(token_id)
        if cached is not None:
            return cached
        text = self._processor.tokenizer.decode([token_id], skip_special_tokens=True).strip()
        if not text or text.startswith("<") or text.endswith(">"):
            result = False
        else:
            result = any(ch.isalnum() for ch in text)
        self._word_cache[token_id] = result
        return result

    @property
    def language(self) -> str | None:
        if self._processor is None:
            return None
        full = self._processor.tokenizer.decode(
            self.ids, skip_special_tokens=False
        )
        match = _LANG_TAG.search(full)
        return match.group(1) if match else None

    @property
    def processed_samples(self) -> int:
        """Сколько сэмплов аудио движок уже прошёл декодером (оценка по кадрам)."""
        session = self._session
        if session is None:
            return 0
        durs = self._read_durations(session)
        if not durs:
            return 0
        frames = sum(durs)
        return max(0, (frames - self.lookahead) * self._samples_per_frame)

    @property
    def queue_chunks(self) -> int:
        """Сколько элементов лежит в очереди входных чанков движка."""
        session = self._session
        if session is None:
            return 0
        try:
            return int(session.in_q.qsize())
        except Exception:
            return 0

    def token_timeline(self) -> list[int | None] | None:
        """Для каждого token id — позиция в engine-аудио (в сэмплах) или None.

        Модель отдаёт токены с задержкой; `_step_durations` хранит advance
        (в encoder frames) на каждый сгенерированный токен. Кадр до токена i
        (i — индекс в ids, ids[0] — стартовый токен) равен сумме advance до
        собственного шага токена.
        """
        session = self._session
        if session is None or self._processor is None:
            return None
        ids = session.snapshot_ids()
        if not ids:
            return []
        durs = self._read_durations(session)
        if durs is None:
            return None
        timeline: list[int | None] = [None] * len(ids)
        timeline[0] = 0
        prefix = 0
        for i in range(1, len(ids)):
            if i - 1 >= len(durs):
                break
            # frame_idx * samples_per_frame — момент, когда токен декодирован.
            # Модель отдаёт слово с задержкой (lookahead), но VAD-окно фразы
            # включает хвост тишины, поэтому слово попадает в своё окно.
            timeline[i] = prefix * self._samples_per_frame
            prefix += durs[i - 1]
        return timeline


@dataclass
class SessionConfig:
    # модель отдаёт последний токен после чанка с правым контекстом; 120 мс мало
    finalize_delay_ms: int = 350
    partial_interval_ms: int = 100
    min_utterance_ms: int = 250
    # Сколько ждать, чтобы движок догнал конец фразы при обычном finalize
    engine_wait_ms: int = 1500
    # Таймаут ожидания догнанного аудио при flush
    flush_timeout_ms: int = 3000
    # Режим пауз: не кормить движок тишиной, досыпать хвост нулей на SpeechEnd,
    # возвращать pre-roll перед новой речью и сбрасывать движок после долгой тишины.
    # По умолчанию выключен, чтобы не менять поведение старых unit-тестов/вызовов;
    # worker включает его явно.
    pause_gating: bool = False
    pre_roll_ms: int = 0
    idle_reset_ms: int = 2000


@dataclass
class _Utterance:
    id: int
    turn_id: str
    start_session: int
    start_engine: int
    end_session: int | None = None
    end_engine: int | None = None
    forced: bool = False
    pending_at_ms: int | None = None
    started_mono_ms: int | None = None
    last_partial_ms: int | None = None


class SessionStateMachine:
    """События `ready/speech.start/partial/final/speech.end` поверх VAD + engine.

    В continuous-режиме движок не сбрасывается между фразами: границы фраз
    задаёт VAD, а текст фразы — токены, чьё аудио-время попало в окно фразы.
    """

    def __init__(self, engine: StreamingAsrEngine, vad: EndpointingVad,
                 gen: int = 1, config: SessionConfig | None = None,
                 language: str | None = None):
        self.engine = engine
        self.vad = vad
        self.gen = gen
        self.language = language
        self.cfg = config or SessionConfig()
        self.utterance_id = 0
        self.in_speech = False
        self.current: _Utterance | None = None
        self.pending_final: _Utterance | None = None
        # Фразы, чей final ждёт, пока движок догонит их аудио по времени,
        # но уже пришёл speech.start следующей фразы (upper — её начало).
        self.deferred: list[tuple[_Utterance, int | None]] = []
        self.utterances: list[_Utterance] = []
        self.last_partial_at = 0
        self.last_partial_text = ""
        self.stream_samples = 0
        self.pad_samples = 0  # сэмплы нулей, добавленные в движок на flush (legacy)
        self.engine_fed_samples = 0  # всего сэмплов подано в движок (вкл. паддинг/pre-roll)
        self.finalized_id = 0
        # --- pause gating (pause_gating=True) ---
        self.engine_active = False
        self.segment_start_session: int | None = None
        self.segment_start_engine: int | None = None
        self.history: list[float] = []
        self.history_start = 0
        self.history_limit = max(self._pre_roll_samples() + SAMPLE_RATE, SAMPLE_RATE * 2)
        self.idle_samples = 0
        self.need_idle_reset = False
        self.lifecycle: list[dict] = []

    def _pre_roll_samples(self) -> int:
        return max(0, int(self.cfg.pre_roll_ms * SAMPLE_RATE / 1000.0))

    def _record_lifecycle(self, event: str, **fields) -> None:
        self.lifecycle.append({"event": event, **fields})

    def drain_lifecycle(self) -> list[dict]:
        items, self.lifecycle = self.lifecycle, []
        return items

    def _feed_engine(self, samples: Sequence[float]) -> None:
        if not samples:
            return
        self.engine.feed(samples)
        self.engine_fed_samples += len(samples)

    def _session_to_engine(self, sample: int) -> int:
        """Перевести sample из session-таймлайна в audio-таймлайн движка.

        При pause gating между фразами в движок не идут пропущенная тишина и
        добавленные нули, поэтому глобального offset недостаточно — маппинг
        линейный внутри текущего активного сегмента.
        """
        if self.segment_start_session is not None and self.segment_start_engine is not None:
            return self.segment_start_engine + (sample - self.segment_start_session)
        return sample + self.pad_samples

    def _append_history(self, samples: Sequence[float]) -> None:
        self.history.extend(samples)
        overflow = len(self.history) - self.history_limit
        if overflow > 0:
            del self.history[:overflow]
            self.history_start += overflow

    def _pad_engine_on_pause(self) -> int:
        pad_fn = getattr(self.engine, "pad_flush", None)
        pad = 0
        if callable(pad_fn):
            pad = max(0, int(pad_fn() or 0))
        self.engine_fed_samples += pad
        return pad

    def _idle_reset(self) -> None:
        idle_ms = round(self.idle_samples * 1000.0 / SAMPLE_RATE, 1)
        self._record_lifecycle(
            "engine.idle_reset", gen=self.gen, idleMs=idle_ms,
            language=self.language,
        )
        try:
            self.engine.reset(self.language)
        except Exception as exc:
            self._record_lifecycle("engine.reset_error", gen=self.gen, error=str(exc))
        self.engine_fed_samples = 0
        self.pad_samples = 0
        self.engine_active = False
        self.segment_start_session = None
        self.segment_start_engine = None
        self.utterances = []
        self.pending_final = None
        self.deferred = []
        self.current = None
        self.in_speech = False
        self.last_partial_text = ""
        self.idle_samples = 0
        self.need_idle_reset = False

    # -- срезы токенов ----------------------------------------------------
    def _tolerance(self) -> int:
        return int(getattr(self.engine, "frame_tolerance_samples", 0) or 0)

    def _is_word(self, index: int) -> bool:
        fn = getattr(self.engine, "token_is_word", None)
        if callable(fn):
            return bool(fn(index))
        return True

    def _word_owner(self, sample: int) -> int | None:
        utts = self.utterances
        if not utts:
            return None
        tol = self._tolerance()
        for ut in utts:
            if sample < ut.start_engine - tol:
                continue
            if ut.end_engine is None or sample <= ut.end_engine + tol:
                return ut.id
        prev = None
        nxt = None
        for ut in utts:
            if ut.end_engine is not None and ut.end_engine <= sample:
                prev = ut
            elif ut.start_engine > sample and nxt is None:
                nxt = ut
        if prev is not None and nxt is not None:
            mid = (prev.end_engine + nxt.start_engine) // 2
            return prev.id if sample <= mid else nxt.id
        if prev is not None:
            return prev.id
        if nxt is not None:
            return nxt.id
        return None

    def _indices_for(self, ut: _Utterance, upper_engine: int | None = None) -> list[int]:
        """Токены фразы: от её первого слова до первого слова следующей.

        Слова привязываются к VAD-окну по времени декодирования; пунктуация,
        пробелы и теги языка берутся по порядку токенов между словами, поэтому
        задержанная пунктуация не утекает в следующую фразу.
        """
        getter = getattr(self.engine, "token_timeline", None)
        timeline = getter() if callable(getter) else None
        if not timeline:
            return []
        owned: list[int] = []
        later_first: int | None = None
        for index, t in enumerate(timeline):
            if t is None or not self._is_word(index):
                continue
            owner = self._word_owner(t)
            if owner == ut.id:
                owned.append(index)
            elif owned and owner is not None and owner > ut.id:
                if later_first is None:
                    later_first = index
        if not owned:
            return []
        last = owned[-1]
        if later_first is not None and later_first <= last:
            later_first = None
        if later_first is None:
            for index in range(last + 1, len(timeline)):
                t = timeline[index]
                if t is None or not self._is_word(index):
                    continue
                owner = self._word_owner(t)
                if owner is not None and owner > ut.id:
                    later_first = index
                    break
        end = later_first if later_first is not None else len(timeline)
        return list(range(owned[0], end))

    def _decode(self, indices: Sequence[int]) -> str:
        if not indices:
            return ""
        decoder = getattr(self.engine, "decode_indices", None)
        if callable(decoder):
            return decoder(indices)
        if hasattr(self.engine, "decode_from"):
            return self.engine.decode_from(indices[0]).strip()
        return ""

    def _language_for(self, indices: Sequence[int]) -> str | None:
        if not indices:
            return None
        getter = getattr(self.engine, "languages_in", None)
        if callable(getter):
            return getter(indices)
        return getattr(self.engine, "language", None)

    def _caught_up(self, ut: _Utterance, upper_engine: int | None = None) -> bool:
        processed = getattr(self.engine, "processed_samples", None)
        if upper_engine is not None:
            # Ждём первое слово следующей фразы: все токены предыдущей (включая
            # отложенную пунктуацию и тег языка) идут в потоке раньше него.
            getter = getattr(self.engine, "token_timeline", None)
            timeline = getter() if callable(getter) else None
            if timeline:
                for index, t in enumerate(timeline):
                    if t is None or not self._is_word(index):
                        continue
                    owner = self._word_owner(t)
                    if owner is not None and owner > ut.id:
                        return True
            nxt = next((u for u in self.utterances if u.id == ut.id + 1), None)
            if (nxt is not None and nxt.end_engine is not None
                    and isinstance(processed, int) and processed >= nxt.end_engine):
                return True
        if not isinstance(processed, int):
            return True
        target = upper_engine - self._tolerance() if upper_engine is not None else ut.end_engine
        if target is None:
            return True
        return processed >= target

    def telemetry(self) -> dict:
        """Наблюдаемость очереди движка для лог-строк событий."""
        out: dict = {}
        processed = getattr(self.engine, "processed_samples", None)
        if isinstance(processed, int):
            out["processedMs"] = round(processed / 16.0, 1)
            fed = self.engine_fed_samples
            out["backlogMs"] = round(max(0, fed - processed) / 16.0, 1)
        else:
            out["processedMs"] = None
            out["backlogMs"] = None
        queue_chunks = getattr(self.engine, "queue_chunks", None)
        if callable(queue_chunks):
            try:
                queue_chunks = queue_chunks()
            except Exception:
                queue_chunks = None
        out["engineQueueChunks"] = int(queue_chunks) if isinstance(queue_chunks, int) else 0
        return out

    def _emit_deferred(self, events: list[dict], now_ms: int) -> None:
        while self.deferred:
            ut, upper = self.deferred[0]
            at_ms = ut.pending_at_ms if ut.pending_at_ms is not None else now_ms
            overdue = now_ms - at_ms >= self.cfg.finalize_delay_ms + self.cfg.engine_wait_ms
            if self._caught_up(ut, upper) or overdue:
                self.deferred.pop(0)
                events.extend(self._finalize(ut, upper_engine=upper, deferred=True, now_ms=now_ms))
            else:
                break

    def on_audio(self, samples: Sequence[float], now_ms: int) -> list[dict]:
        events: list[dict] = []
        chunk_start = self.stream_samples
        chunk_len = len(samples)
        self.stream_samples = chunk_start + chunk_len
        chunk_end = self.stream_samples

        if self.cfg.pause_gating:
            self._append_history(samples)
            vad_events = list(self.vad.feed(samples))
            fed_this_chunk = False
            speech_starts = [e for e in vad_events if isinstance(e, SpeechStart)]
            if not self.engine_active and speech_starts:
                # Возобновляем подачу с pre-roll из истории, чтобы не потерять
                # первый слог после паузы.
                pre = self._pre_roll_samples()
                feed_start = min(chunk_start, speech_starts[0].sample - pre)
                feed_start = max(self.history_start, max(0, feed_start))
                rel0 = feed_start - self.history_start
                rel1 = chunk_end - self.history_start
                feed_samples = self.history[rel0:rel1]
                engine_start = self.engine_fed_samples
                self._feed_engine(feed_samples)
                self.segment_start_session = feed_start
                self.segment_start_engine = engine_start
                self.engine_active = True
                fed_this_chunk = True
                self._record_lifecycle(
                    "engine.resume", gen=self.gen, feedSamples=len(feed_samples),
                    preRollSamples=max(0, chunk_start - feed_start),
                )
            elif self.engine_active and not fed_this_chunk:
                self._feed_engine(samples)
                fed_this_chunk = True
            # paused and no speech.start: silence is not fed to the engine
        else:
            vad_events = list(self.vad.feed(samples))

        engine_mapping = self.cfg.pause_gating
        if not engine_mapping:
            self._feed_engine(samples)

        speech_ended = False
        for event in vad_events:
            if isinstance(event, SpeechStart):
                engine_start = (
                    self._session_to_engine(event.sample)
                    if engine_mapping else event.sample + self.pad_samples
                )
                # Если предыдущая фраза ещё ждёт finalize, новый speech.start не должен
                # съедать её final: откладываем её до момента, когда движок догонит
                # её аудио, но speech.start новой фразы (barge-in) отдаём сразу.
                if self.pending_final is not None:
                    self.deferred.append((self.pending_final, engine_start))
                    self.pending_final = None
                self.in_speech = True
                self.utterance_id += 1
                self.current = _Utterance(
                    id=self.utterance_id,
                    turn_id=uuid.uuid4().hex,
                    start_session=event.sample,
                    start_engine=engine_start,
                    started_mono_ms=now_ms,
                )
                self.utterances.append(self.current)
                self.pending_final = None
                self.last_partial_text = ""
                self.idle_samples = 0
                events.append({
                    "type": "speech.start", "gen": self.gen,
                    "utteranceId": self.utterance_id,
                    "turnId": self.current.turn_id,
                    "t": round(event.sample / SAMPLE_RATE, 3),
                    "tMs": round(event.sample / 16.0, 1),
                })
            elif isinstance(event, SpeechEnd):
                ut = self.current
                self.in_speech = False
                if ut is not None:
                    ut.end_session = event.sample
                    ut.end_engine = (
                        self._session_to_engine(event.sample)
                        if engine_mapping else event.sample + self.pad_samples
                    )
                    ut.forced = event.forced
                    ut.pending_at_ms = now_ms
                    self.pending_final = ut
                    self.current = None
                    self.need_idle_reset = True
                    speech_ended = True
                    events.append({
                        "type": "speech.end", "gen": self.gen,
                        "utteranceId": ut.id,
                        "turnId": ut.turn_id,
                        "t": round(event.sample / SAMPLE_RATE, 3),
                        "tMs": round(event.sample / 16.0, 1),
                    })

        if self.cfg.pause_gating and speech_ended and self.engine_active:
            pad = self._pad_engine_on_pause()
            self._record_lifecycle(
                "engine.pause", gen=self.gen, padSamples=pad,
                backlogMs=self.telemetry().get("backlogMs"),
            )
            self.engine_active = False
            self.segment_start_session = None
            self.segment_start_engine = None

        self._emit_deferred(events, now_ms)

        if (self.in_speech and self.current is not None
                and now_ms - self.last_partial_at >= self.cfg.partial_interval_ms):
            indices = self._indices_for(self.current)
            text = self._decode(indices)
            if text and text != self.last_partial_text:
                ut = self.current
                since_start = (
                    max(0, now_ms - ut.started_mono_ms)
                    if ut.started_mono_ms is not None else None
                )
                since_last = (
                    max(0, now_ms - ut.last_partial_ms)
                    if ut.last_partial_ms is not None else since_start
                )
                events.append({
                    "type": "partial", "gen": self.gen,
                    "utteranceId": ut.id, "turnId": ut.turn_id,
                    "text": text,
                    "tMs": round(self.stream_samples / 16.0, 1),
                    "sinceSpeechStartMs": since_start,
                    "sinceLastPartialMs": since_last,
                })
                ut.last_partial_ms = now_ms
                self.last_partial_text = text
            self.last_partial_at = now_ms

        if self.pending_final is not None:
            ut = self.pending_final
            at_ms = ut.pending_at_ms if ut.pending_at_ms is not None else now_ms
            waited = now_ms - at_ms
            if waited >= self.cfg.finalize_delay_ms + self.cfg.engine_wait_ms:
                events.extend(self._finalize(ut, now_ms=now_ms))
            elif waited >= self.cfg.finalize_delay_ms and self._caught_up(ut):
                events.extend(self._finalize(ut, now_ms=now_ms))

        if self.cfg.pause_gating:
            if not self.in_speech:
                self.idle_samples += chunk_len
            else:
                self.idle_samples = 0
            idle_threshold = int(self.cfg.idle_reset_ms * SAMPLE_RATE / 1000.0)
            if (self.need_idle_reset and not self.in_speech and self.current is None
                    and self.pending_final is None and not self.deferred
                    and self.idle_samples >= idle_threshold):
                self._idle_reset()
        return events

    def on_flush(self, now_ms: int) -> list[dict]:
        if self.utterance_id == 0 and not self.deferred:
            return []
        if (self.pending_final is None and not self.in_speech and not self.deferred
                and self.finalized_id == self.utterance_id):
            return []  # final этой фразы уже отправлен

        ut = self.pending_final or self.current
        if ut is not None and self.in_speech and self.current is ut:
            ut.end_session = self.stream_samples
            if self.cfg.pause_gating and self.segment_start_session is not None:
                ut.end_engine = self._session_to_engine(self.stream_samples)
            else:
                ut.end_engine = self.stream_samples + self.pad_samples

        targets = [u.end_engine for u, _ in self.deferred if u.end_engine is not None]
        if ut is not None and ut.end_engine is not None:
            targets.append(ut.end_engine)
        if not targets and ut is None:
            return []

        # Досыпаем нули, чтобы движок дочитал незавершённый чанк и lookahead.
        # В pause-gating на SpeechEnd хвост уже досыпали; второй раз не нужно.
        need_pad = not (self.cfg.pause_gating and not self.engine_active)
        pad_fn = getattr(self.engine, "pad_flush", None)
        if need_pad and callable(pad_fn):
            pad = max(0, int(pad_fn() or 0))
            if self.cfg.pause_gating:
                self.engine_fed_samples += pad
            else:
                self.pad_samples += pad
                self.engine_fed_samples += pad

        health = getattr(self.engine, "ensure_healthy", None)
        if callable(health):
            health()

        processed = getattr(self.engine, "processed_samples", None)
        target = max(targets) if targets else None
        if isinstance(processed, int) and target is not None:
            deadline = time.monotonic() + self.cfg.flush_timeout_ms / 1000
            while processed < target and time.monotonic() < deadline:
                if callable(health):
                    health()
                time.sleep(0.01)
                processed = self.engine.processed_samples

        events: list[dict] = []
        while self.deferred:
            prev, upper = self.deferred.pop(0)
            events.extend(self._finalize(prev, upper_engine=upper, deferred=True, now_ms=now_ms))
        if ut is not None:
            if self.pending_final is ut:
                self.pending_final = None
            events.extend(self._finalize(ut, now_ms=now_ms))
        # Flush закрывает фразу силами потребителя (push-to-talk): VAD должен
        # забыть in_speech, иначе следующая речь не даст speech.start и зависнет.
        reset_utterance = getattr(self.vad, "reset_utterance", None)
        if callable(reset_utterance):
            reset_utterance()
        if self.cfg.pause_gating:
            self.engine_active = False
            self.segment_start_session = None
            self.segment_start_engine = None
            self.idle_samples = 0
            if self.need_idle_reset:
                self.idle_samples = 0
        return events

    def on_reset(self, gen: int, language: str) -> list[dict]:
        self.engine.reset(language)
        self.vad.reset()
        self.gen = gen
        self.language = language
        self.in_speech = False
        self.current = None
        self.pending_final = None
        self.deferred = []
        self.utterances = []
        self.last_partial_text = ""
        self.last_partial_at = 0
        self.stream_samples = 0
        self.pad_samples = 0
        self.engine_fed_samples = 0
        self.finalized_id = 0
        self.engine_active = False
        self.segment_start_session = None
        self.segment_start_engine = None
        self.history = []
        self.history_start = 0
        self.idle_samples = 0
        self.need_idle_reset = False
        self.lifecycle = []
        return [{
            "type": "ready", "gen": gen, "engine": "transformers",
            "model": getattr(self.engine, "model_id", "unknown"),
            "sampleRate": SAMPLE_RATE,
        }]

    def on_close(self) -> None:
        try:
            self.engine.close()
        except Exception as exc:
            jsonlog.emit(log, jsonlog.make_record(
                jsonlog.SERVICE_STREAMING, "engine.close_error", "ERROR", error=str(exc),
            ))

    def _finalize(
        self,
        ut: _Utterance,
        upper_engine: int | None = None,
        deferred: bool = False,
        now_ms: int | None = None,
    ) -> list[dict]:
        if self.pending_final is ut:
            self.pending_final = None
        was_current = self.current is ut
        if was_current:
            self.current = None
        end_session = ut.end_session if ut.end_session is not None else self.stream_samples
        indices = self._indices_for(ut, upper_engine=upper_engine)
        text = self._decode(indices)
        duration_ms = (end_session - ut.start_session) / (SAMPLE_RATE / 1000)
        if duration_ms < self.cfg.min_utterance_ms:
            text = ""
        event = {
            "type": "final", "gen": self.gen, "utteranceId": ut.id,
            "turnId": ut.turn_id,
            "text": text,
            "startMs": round(ut.start_session / (SAMPLE_RATE / 1000), 1),
            "endMs": round(end_session / (SAMPLE_RATE / 1000), 1),
            "durationMs": round(duration_ms, 1),
            "tMs": round(end_session / 16.0, 1),
        }
        if ut.pending_at_ms is not None and now_ms is not None:
            event["finalizeLatencyMs"] = max(0, now_ms - ut.pending_at_ms)
        if deferred:
            event["deferred"] = True
        language = self._language_for(indices)
        if language:
            event["language"] = language  # аддитивное поле, потребители могут игнорировать
        if ut.forced:
            event["forced"] = True
        if was_current or self.current is None:
            self.last_partial_text = ""
        if was_current:
            self.in_speech = False
        self.finalized_id = max(self.finalized_id, ut.id)
        return [event]
