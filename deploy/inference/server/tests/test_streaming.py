"""Unit-тесты streaming-логики без GPU/transformers.

Запуск из корня репозитория:
    python3 deploy/inference/server/tests/test_streaming.py -v

Тесты VAD/сессии/декодера работают на stdlib. Тесты лимитов требуют fastapi
(в образе он есть) и пропускаются локально.
"""
from __future__ import annotations

import os
import sys
import unittest

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SERVER_DIR)

from asr import (  # noqa: E402
    PrefixDecoder,
    SessionConfig,
    SessionStateMachine,
    normalize_language,
)
from vad import (  # noqa: E402
    EndpointingVad,
    SpeechEnd,
    SpeechStart,
    VadConfig,
    WINDOW_SAMPLES,
)

try:
    import streaming  # noqa: E402

    HAS_FASTAPI = True
except ImportError:  # pragma: no cover - локально fastapi нет
    HAS_FASTAPI = False


class FakeTokenizer:
    def decode(self, ids, skip_special_tokens=True):
        return " ".join(f"w{i}" for i in ids)


class FakeEngine:
    model_id = "fake"

    def __init__(self):
        self._ids: list[int] = []
        self._samples = 0
        self._language: str | None = None
        self.closed = 0
        self.started = 0

    def start(self, language):
        self._ids = []
        self._samples = 0
        self._language = language
        self.started += 1

    def feed(self, samples):
        self._samples += len(samples)
        while len(self._ids) < self._samples // 1600:
            self._ids.append(len(self._ids))

    @property
    def ids(self):
        return list(self._ids)

    @property
    def text(self):
        return self.decode_from(0)

    @property
    def language(self):
        return self._language

    def decode_from(self, token_index):
        return " ".join(f"w{i}" for i in self._ids[token_index:])

    def close(self):
        self.closed += 1

    def reset(self, language=None):
        self.start(language or "")


class FakeVad:
    def __init__(self, script):
        self.script = script
        self.calls = 0

    def feed(self, samples):
        events = self.script[self.calls] if self.calls < len(self.script) else []
        self.calls += 1
        return events

    def reset(self):
        self.calls = 0


class VadTests(unittest.TestCase):
    def test_speech_start_and_end(self):
        windows = [0.0] * 20 + [0.9] * 10 + [0.0] * 20
        counter = {"i": 0}

        def probability(chunk):
            index = counter["i"]
            counter["i"] += 1
            return windows[index] if index < len(windows) else 0.0

        vad = EndpointingVad(
            probability,
            VadConfig(min_speech_ms=150, min_silence_ms=500, speech_pad_ms=100),
        )
        events = vad.feed([0.0] * (WINDOW_SAMPLES * 50))
        starts = [event for event in events if isinstance(event, SpeechStart)]
        ends = [event for event in events if isinstance(event, SpeechEnd)]
        self.assertEqual(len(starts), 1)
        self.assertEqual(len(ends), 1)
        self.assertEqual(starts[0].sample, 20 * WINDOW_SAMPLES)
        # речь 20..30 окон (до 15360), 16 окон тишины -> endpoint,
        # + speech_pad 100 мс (1600 сэмплов)
        self.assertEqual(ends[0].sample, 30 * WINDOW_SAMPLES + 1600)
        self.assertFalse(ends[0].forced)

    def test_max_utterance_forces_end(self):
        probability = lambda chunk: 0.9  # noqa: E731
        vad = EndpointingVad(
            probability,
            VadConfig(min_speech_ms=150, min_silence_ms=500, max_utterance_ms=1000),
        )
        events = vad.feed([0.0] * (WINDOW_SAMPLES * 100))
        ends = [event for event in events if isinstance(event, SpeechEnd)]
        self.assertTrue(ends)
        self.assertTrue(ends[0].forced)


class DecoderTests(unittest.TestCase):
    def test_full_prefix_decode_keeps_spaces(self):
        decoder = PrefixDecoder(FakeTokenizer())
        decoder.put([1])
        decoder.put([2, 3])
        decoder.put([4])
        self.assertEqual(decoder.text, "w1 w2 w3 w4")
        self.assertEqual(decoder.snapshot_ids(), [1, 2, 3, 4])


class SessionTests(unittest.TestCase):
    def make_session(self, vad_script, config=None):
        engine = FakeEngine()
        engine.start("ru")
        vad = FakeVad(vad_script)
        return SessionStateMachine(
            engine, vad, gen=1, config=config or SessionConfig(finalize_delay_ms=120)
        ), engine

    def test_partial_final_and_speech_events(self):
        script = [
            [],                              # feed 1
            [SpeechStart(0)],                # feed 2
            [],                              # feed 3
            [],                              # feed 4 -> partial
            [SpeechEnd(4800)],               # feed 5
            [], [], [],                      # feeds 6-8 -> finalize delay
            [],                              # feed 9
        ]
        session, engine = self.make_session(script)
        events: list[dict] = []
        for index in range(9):
            events.extend(session.on_audio([0.0] * 1600, now_ms=index * 40))

        kinds = [event["type"] for event in events]
        self.assertIn("speech.start", kinds)
        self.assertIn("speech.end", kinds)
        self.assertIn("partial", kinds)
        finals = [event for event in events if event["type"] == "final"]
        self.assertEqual(len(finals), 1)
        self.assertTrue(finals[0]["text"])
        self.assertEqual(finals[0]["startMs"], 0.0)
        self.assertEqual(finals[0]["endMs"], 300.0)
        self.assertEqual(finals[0]["language"], "ru")

    def test_second_utterance_uses_token_slice(self):
        script = [
            [SpeechStart(0)],
            [SpeechEnd(4800)],
            [], [], [],                 # final of utterance 1
            [SpeechStart(8000)],
            [SpeechEnd(12800)],
            [], [], [],                 # final of utterance 2
        ]
        session, engine = self.make_session(script)
        events: list[dict] = []
        for index in range(len(script)):
            events.extend(session.on_audio([0.0] * 1600, now_ms=index * 40))
        finals = [event for event in events if event["type"] == "final"]
        self.assertEqual(len(finals), 2)
        self.assertEqual(finals[0]["utteranceId"], 1)
        self.assertEqual(finals[1]["utteranceId"], 2)
        self.assertNotEqual(finals[0]["text"], finals[1]["text"])

    def test_short_utterance_gives_empty_final(self):
        script = [
            [SpeechStart(0)],
            [SpeechEnd(1600)],  # 100 мс < min_utterance 250 мс
            [], [], [],
        ]
        session, _ = self.make_session(script)
        events: list[dict] = []
        for index in range(len(script)):
            events.extend(session.on_audio([0.0] * 1600, now_ms=index * 40))
        finals = [event for event in events if event["type"] == "final"]
        self.assertEqual(len(finals), 1)
        self.assertEqual(finals[0]["text"], "")

    def test_flush_forces_final(self):
        script = [[SpeechStart(0)], [], []]
        session, _ = self.make_session(script)
        events: list[dict] = []
        for index in range(3):
            events.extend(session.on_audio([0.0] * 1600, now_ms=index * 40))
        events.extend(session.on_flush(now_ms=200))
        finals = [event for event in events if event["type"] == "final"]
        self.assertEqual(len(finals), 1)

    def test_new_speech_finalizes_pending_final(self):
        script = [
            [SpeechStart(0)],
            [SpeechEnd(4800)],
            [SpeechStart(8000)],  # приходит раньше finalize_delay
            [], [], [], [],
        ]
        session, _ = self.make_session(script)
        events: list[dict] = []
        for index in range(len(script)):
            events.extend(session.on_audio([0.0] * 1600, now_ms=index * 40))
        finals = [event for event in events if event["type"] == "final"]
        starts = [event for event in events if event["type"] == "speech.start"]
        self.assertEqual(len(finals), 1)
        self.assertEqual(finals[0]["utteranceId"], 1)
        self.assertEqual(starts[0]["utteranceId"], 1)
        self.assertEqual(starts[1]["utteranceId"], 2)
        self.assertLess(events.index(finals[0]), events.index(starts[1]))

    def test_reset_bumps_gen(self):
        session, engine = self.make_session([[SpeechStart(0)]])
        session.on_audio([0.0] * 1600, now_ms=0)
        events = session.on_reset(2, "ru")
        ready = [event for event in events if event["type"] == "ready"]
        self.assertEqual(len(ready), 1)
        self.assertEqual(ready[0]["gen"], 2)
        self.assertEqual(engine.started, 2)  # start + reset

    def test_normalize_language(self):
        self.assertEqual(normalize_language("ru"), "ru-RU")
        self.assertEqual(normalize_language("auto"), "auto")
        self.assertEqual(normalize_language(None), "auto")
        self.assertEqual(normalize_language("de-DE"), "de-DE")


@unittest.skipUnless(HAS_FASTAPI, "fastapi не установлен локально")
class RegistryTests(unittest.TestCase):
    def test_global_and_per_consumer_limits(self):
        registry = streaming.SessionRegistry(max_sessions=2, max_per_consumer=1)
        self.assertTrue(registry.try_acquire("a"))
        self.assertFalse(registry.try_acquire("a"))
        self.assertTrue(registry.try_acquire("b"))
        self.assertFalse(registry.try_acquire("c"))
        registry.release("a")
        self.assertTrue(registry.try_acquire("c"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
