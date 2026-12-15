"""Silero VAD + endpointing state machine для streaming ASR.

Модуль не зависит от numpy/torch на уровне импорта: чистая логика работает с
последовательностями сэмплов, а Silero-обёртка подключается лениво. Это позволяет
тестировать endpointing без GPU и без установленного silero-vad.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Sequence

SAMPLE_RATE = 16_000
WINDOW_SAMPLES = 512  # 32 мс — окно Silero для 16 кГц


def _ms_to_samples(ms: int) -> int:
    return int(SAMPLE_RATE * ms / 1000)


@dataclass(frozen=True)
class VadConfig:
    threshold: float = 0.5
    min_speech_ms: int = 150
    min_silence_ms: int = 500
    speech_pad_ms: int = 100
    pre_roll_ms: int = 500
    min_utterance_ms: int = 250
    max_utterance_ms: int = 30_000


@dataclass(frozen=True)
class SpeechStart:
    sample: int  # начало речи в сэмплах от начала сессии


@dataclass(frozen=True)
class SpeechEnd:
    sample: int  # конец речи (начало тишины)
    forced: bool = False  # сработал max_utterance_ms


class EndpointingVad:
    """Потоковый endpointing: 512-сэмпловые окна -> speech.start / speech.end.

    `prob_fn(chunk)` должен вернуть вероятность речи для ровно 512 сэмплов.
    Класс хранит хвост, который не дотянул до окна, поэтому `feed` можно звать
    любыми кусками PCM (20–40 мс).
    """

    def __init__(self, prob_fn: Callable[[Sequence[float]], float], config: VadConfig | None = None):
        self._prob = prob_fn
        self.cfg = config or VadConfig()
        self._pending: list[float] = []
        self.pos = 0  # сколько сэмплов уже разобрано
        self.in_speech = False
        self._speech_run = 0  # подряд идущие речевые окна
        self._silence_run = 0  # подряд идущие окна тишины
        self.utterance_start = 0

    def reset(self) -> None:
        self._pending.clear()
        self.pos = 0
        self.in_speech = False
        self._speech_run = 0
        self._silence_run = 0
        self.utterance_start = 0

    def reset_utterance(self) -> None:
        """Закрыть текущую фразу, сохранив абсолютную позицию сэмплов.

        Нужен после `flush`: фраза финализирована потребителем, следующая речь
        должна заново дать `speech.start`, а таймлайн сессии не сдвигается.
        """
        self._pending.clear()
        self.in_speech = False
        self._speech_run = 0
        self._silence_run = 0
        self.utterance_start = self.pos

    def feed(self, samples: Sequence[float]) -> list[SpeechStart | SpeechEnd]:
        events: list[SpeechStart | SpeechEnd] = []
        self._pending.extend(samples)
        min_speech = _ms_to_samples(self.cfg.min_speech_ms)
        min_silence = _ms_to_samples(self.cfg.min_silence_ms)
        max_utterance = _ms_to_samples(self.cfg.max_utterance_ms)
        speech_pad = _ms_to_samples(self.cfg.speech_pad_ms)

        while len(self._pending) >= WINDOW_SAMPLES:
            chunk = self._pending[:WINDOW_SAMPLES]
            del self._pending[:WINDOW_SAMPLES]
            window_end = self.pos + WINDOW_SAMPLES
            self.pos = window_end
            is_speech = self._prob(chunk) >= self.cfg.threshold

            if is_speech:
                self._silence_run = 0
                if not self.in_speech:
                    self._speech_run += WINDOW_SAMPLES
                    if self._speech_run >= min_speech:
                        self.in_speech = True
                        self.utterance_start = window_end - self._speech_run
                        events.append(SpeechStart(self.utterance_start))
                else:
                    self._speech_run += WINDOW_SAMPLES
                    if self.pos - self.utterance_start >= max_utterance:
                        events.append(SpeechEnd(window_end, forced=True))
                        self.in_speech = False
                        self._speech_run = 0
                        self._silence_run = 0
            else:
                self._speech_run = 0
                if self.in_speech:
                    self._silence_run += WINDOW_SAMPLES
                    if self._silence_run >= min_silence:
                        # конец речи = начало накопленной тишины; speech_pad уже включён
                        # в хвост, который сессия продолжает подавать в ASR.
                        end = window_end - self._silence_run + speech_pad
                        events.append(SpeechEnd(min(end, window_end)))
                        self.in_speech = False
                        self._silence_run = 0
                        self._speech_run = 0
        return events


class SileroVadProbability:
    """Ленивая обёртка над silero-vad. Требует torch и silero-vad."""

    def __init__(self):
        from silero_vad import load_silero_vad  # type: ignore

        self._model = load_silero_vad()

    def __call__(self, chunk: Sequence[float]) -> float:
        import torch  # type: ignore

        with torch.no_grad():
            value = self._model(torch.tensor(chunk, dtype=torch.float32), SAMPLE_RATE)
        return float(value.item())
