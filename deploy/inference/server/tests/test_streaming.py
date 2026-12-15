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
    frame_tolerance_samples = 0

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

    @property
    def processed_samples(self):
        return self._samples

    def token_timeline(self):
        return [i * 1600 for i in range(len(self._ids))]

    def decode_indices(self, indices, skip_special_tokens=True):
        return " ".join(f"w{self._ids[i]}" for i in indices if 0 <= i < len(self._ids))

    def languages_in(self, indices):
        return self._language if indices else None

    def token_is_word(self, index):
        return 0 <= index < len(self._ids)

    def decode_from(self, token_index):
        return " ".join(f"w{i}" for i in self._ids[token_index:])

    def pad_flush(self):
        return 0

    def ensure_healthy(self):
        pass

    def close(self):
        self.closed += 1

    def reset(self, language=None):
        self.start(language or "")


class DelayedEngine:
    """Движок, у которого токены появляются с задержкой и имеют аудио-время."""

    model_id = "delayed"
    frame_tolerance_samples = 0

    def __init__(self):
        self.words: list[tuple[int, int, str]] = []  # (token_id, sample, text)
        self._processed = 0
        self._pads = 0
        self.language = None
        self.started = 0
        self.closed = 0
        self.pad_calls = 0

    def start(self, language):
        self.words = []
        self._processed = 0
        self._pads = 0
        self.language = language
        self.started += 1

    def feed(self, samples):
        pass

    @property
    def ids(self):
        return [word[0] for word in self.words]

    @property
    def text(self):
        return self.decode_indices(range(len(self.words)))

    @property
    def processed_samples(self):
        return self._processed

    def token_timeline(self):
        return [word[1] for word in self.words]

    def decode_indices(self, indices, skip_special_tokens=True):
        return " ".join(self.words[i][2] for i in indices if 0 <= i < len(self.words))

    def languages_in(self, indices):
        langs = [self.words[i][2] for i in indices if 0 <= i < len(self.words)]
        tags = [tag for word in langs for tag in __import__("re").findall(r"<([a-z]{2}-[A-Z]{2})>", word)]
        return tags[-1] if tags else None

    def token_is_word(self, index):
        if not (0 <= index < len(self.words)):
            return False
        text = self.words[index][2].strip()
        if not text or (text.startswith("<") and text.endswith(">")):
            return False
        return any(ch.isalnum() for ch in text)

    def decode_from(self, token_index):
        return self.decode_indices(range(token_index, len(self.words)))

    def pad_flush(self):
        self.pad_calls += 1
        self._pads += 1000
        return 1000

    def ensure_healthy(self):
        pass

    def close(self):
        self.closed += 1

    def reset(self, language=None):
        self.start(language or "")


class FakeVad:
    def __init__(self, script):
        self.script = script
        self.calls = 0
        self.utterance_resets = 0

    def feed(self, samples):
        events = self.script[self.calls] if self.calls < len(self.script) else []
        self.calls += 1
        return events

    def reset(self):
        self.calls = 0

    def reset_utterance(self):
        self.utterance_resets += 1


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

    def test_reset_utterance_keeps_timeline_and_allows_new_start(self):
        probability = lambda chunk: 0.9  # noqa: E731
        vad = EndpointingVad(
            probability, VadConfig(min_speech_ms=150, min_silence_ms=500)
        )
        events = vad.feed([0.0] * (WINDOW_SAMPLES * 10))
        starts = [event for event in events if isinstance(event, SpeechStart)]
        self.assertEqual(len(starts), 1)
        vad.reset_utterance()
        self.assertFalse(vad.in_speech)
        events = vad.feed([0.0] * (WINDOW_SAMPLES * 10))
        starts2 = [event for event in events if isinstance(event, SpeechStart)]
        self.assertEqual(len(starts2), 1)
        self.assertGreaterEqual(starts2[0].sample, starts[0].sample + WINDOW_SAMPLES * 10)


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
        # speech.start новой фразы (barge-in) отдаётся сразу, final предыдущей — когда
        # движок догонит её аудио; главное — final не теряется и относится к utt1.
        self.assertEqual(finals[0]["utteranceId"], 1)
        self.assertIn("1", {str(e.get("utteranceId")) for e in finals})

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

    def test_delayed_tokens_sliced_by_audio_time(self):
        engine = DelayedEngine()
        engine.start("auto")
        vad = FakeVad([[SpeechStart(0)], [], [SpeechEnd(4800)], [], [], []])
        session = SessionStateMachine(
            engine, vad, gen=1,
            config=SessionConfig(finalize_delay_ms=50, engine_wait_ms=500),
        )
        events: list[dict] = []
        # речь закончилась, но токены ещё не пришли — final ждёт движок
        events.extend(session.on_audio([0.0] * 1600, now_ms=0))
        events.extend(session.on_audio([0.0] * 1600, now_ms=10))
        events.extend(session.on_audio([0.0] * 1600, now_ms=20))
        errors = [e for e in events if e.get("type") == "final"]
        self.assertEqual(errors, [], "final не должен уходить, пока движок не догнал фразу")
        # токены предыдущей фразы появились позже, но их аудио-время — внутри неё
        engine.words.append((10, 800, "Привет"))
        engine.words.append((11, 4900, "!"))
        engine._processed = 5000
        events.extend(session.on_audio([0.0] * 1600, now_ms=90))
        finals = [e for e in events if e["type"] == "final"]
        self.assertEqual(len(finals), 1)
        self.assertEqual(finals[0]["text"], "Привет !")

    def test_late_tokens_do_not_leak_into_next_utterance(self):
        engine = DelayedEngine()
        engine.start("auto")
        vad = FakeVad([
            [SpeechStart(0)],
            [SpeechEnd(4800)],
            [SpeechStart(8000)],
            [],
            [SpeechEnd(12800)],
            [],
            [],
            [],
        ])
        session = SessionStateMachine(
            engine, vad, gen=1,
            config=SessionConfig(finalize_delay_ms=10, engine_wait_ms=500),
        )
        # у первой фразы токен пришёл после конца аудио, но до нового speech.start
        engine.words.append((20, 1000, "Привет"))
        engine.words.append((21, 9500, "Hello"))
        engine.words.append((22, 9600, "<ru-RU>"))
        engine.words.append((23, 14000, "Бай"))
        engine._processed = 20000
        events: list[dict] = []
        for index in range(8):
            events.extend(session.on_audio([0.0] * 1600, now_ms=index * 10))
        finals = [e for e in events if e["type"] == "final"]
        self.assertEqual(len(finals), 2)
        self.assertEqual(finals[0]["text"], "Привет")
        self.assertEqual(finals[1]["text"], "Hello <ru-RU> Бай")
        self.assertEqual(finals[1]["language"], "ru-RU")

    def test_flush_pads_and_waits_for_engine(self):
        engine = DelayedEngine()
        engine.start("auto")
        vad = FakeVad([[SpeechStart(0)], [], []])
        session = SessionStateMachine(engine, vad, gen=1)
        session.on_audio([0.0] * 1600, now_ms=0)
        session.on_audio([0.0] * 1600, now_ms=40)
        session.on_audio([0.0] * 1600, now_ms=80)
        engine.words.append((30, 100, "How"))
        engine.words.append((31, 900, "are"))
        engine._processed = 5000
        events = session.on_flush(now_ms=80)
        self.assertEqual(engine.pad_calls, 1)
        self.assertEqual(session.pad_samples, 1000)
        finals = [e for e in events if e["type"] == "final"]
        self.assertEqual(len(finals), 1)
        self.assertEqual(finals[0]["text"], "How are")
        # после flush аудио-время следующих событий сдвинуто на добавленные нули
        self.assertEqual(session.pad_samples, 1000)
        self.assertEqual(vad.utterance_resets, 1)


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
