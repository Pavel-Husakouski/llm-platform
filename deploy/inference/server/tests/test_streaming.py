"""Unit-тесты streaming-логики без GPU/transformers.

Запуск из корня репозитория:
    python3 deploy/inference/server/tests/test_streaming.py -v

Тесты VAD/сессии/декодера работают на stdlib. Тесты лимитов требуют fastapi
(в образе он есть) и пропускаются локально.
"""
from __future__ import annotations

import json
import os
import re
import sys
import unittest
from types import SimpleNamespace

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SERVER_DIR)

import jsonlog  # noqa: E402
from asr import (  # noqa: E402
    PrefixDecoder,
    SessionConfig,
    SessionStateMachine,
    TransformersAsrEngine,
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


class GatingEngine(FakeEngine):
    """Движок для тестов pause gating: считает реально поданные сэмплы."""

    def __init__(self, pause_pad=100):
        super().__init__()
        self.pause_pad = pause_pad
        self.fed_lengths: list[int] = []
        self.total_fed = 0
        self.pad_calls = 0
        self.reset_calls: list[str | None] = []

    def start(self, language):
        super().start(language)
        self.total_fed = 0
        self.fed_lengths = []

    def feed(self, samples):
        self.total_fed += len(samples)
        self.fed_lengths.append(len(samples))
        super().feed(samples)

    @property
    def processed_samples(self):
        return self.total_fed

    def pad_flush(self):
        self.pad_calls += 1
        self.total_fed += self.pause_pad
        return self.pause_pad

    def reset(self, language=None):
        self.reset_calls.append(language)
        self.start(language)
        self.started += 1

    def token_timeline(self):
        return []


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

    def test_text_is_decoded_lazily_and_cached(self):
        class CountingTokenizer(FakeTokenizer):
            calls = 0

            def decode(self, ids, skip_special_tokens=True):
                CountingTokenizer.calls += 1
                return super().decode(ids, skip_special_tokens)

        decoder = PrefixDecoder(CountingTokenizer())
        for value in range(100):
            decoder.put([value])
        self.assertEqual(CountingTokenizer.calls, 0)
        text = decoder.text
        self.assertEqual(CountingTokenizer.calls, 1)
        self.assertEqual(decoder.text, text)
        self.assertEqual(CountingTokenizer.calls, 1)
        decoder.put([100])
        self.assertEqual(CountingTokenizer.calls, 1)
        self.assertTrue(decoder.text.endswith("w100"))
        self.assertEqual(CountingTokenizer.calls, 2)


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


    def test_turn_id_on_all_utterance_events(self):
        script = [
            [SpeechStart(0)],
            [],
            [],
            [],
            [SpeechEnd(4800)],
            [], [], [],
        ]
        session, _ = self.make_session(script)
        events: list[dict] = []
        for index in range(len(script)):
            events.extend(session.on_audio([0.0] * 1600, now_ms=index * 100))
        turn_ids = {
            event["turnId"]
            for event in events
            if event["type"] in ("speech.start", "partial", "speech.end", "final")
        }
        self.assertEqual(len(turn_ids), 1)
        turn_id = next(iter(turn_ids))
        self.assertRegex(turn_id, r"^[0-9a-f]{32}$")
        for event in events:
            if event["type"] in ("speech.start", "partial", "speech.end", "final"):
                self.assertEqual(event["turnId"], turn_id)
        partials = [event for event in events if event["type"] == "partial"]
        self.assertTrue(partials)
        first = partials[0]
        self.assertIn("tMs", first)
        self.assertIn("sinceSpeechStartMs", first)
        self.assertIn("sinceLastPartialMs", first)
        self.assertIsNotNone(first["sinceSpeechStartMs"])
        final = [event for event in events if event["type"] == "final"][0]
        self.assertIn("durationMs", final)
        self.assertEqual(final["durationMs"], round(final["endMs"] - final["startMs"], 1))

    def test_turn_ids_unique_between_utterances(self):
        script = [
            [SpeechStart(0)],
            [SpeechEnd(4800)],
            [], [], [],
            [SpeechStart(8000)],
            [SpeechEnd(12800)],
            [], [], [],
        ]
        session, _ = self.make_session(script)
        events: list[dict] = []
        for index in range(len(script)):
            events.extend(session.on_audio([0.0] * 1600, now_ms=index * 40))
        starts = [event for event in events if event["type"] == "speech.start"]
        finals = [event for event in events if event["type"] == "final"]
        self.assertEqual(len(starts), 2)
        self.assertEqual(len(finals), 2)
        self.assertNotEqual(starts[0]["turnId"], starts[1]["turnId"])
        self.assertEqual(finals[0]["turnId"], starts[0]["turnId"])
        self.assertEqual(finals[1]["turnId"], starts[1]["turnId"])

    def test_deferred_final_keeps_turn_id_and_latency(self):
        script = [
            [SpeechStart(0)],
            [SpeechEnd(4800)],
            [SpeechStart(8000)],
            [], [], [], [],
        ]
        session, _ = self.make_session(
            script, config=SessionConfig(finalize_delay_ms=120, engine_wait_ms=1500)
        )
        events: list[dict] = []
        for index in range(len(script)):
            events.extend(session.on_audio([0.0] * 1600, now_ms=index * 40))
        starts = [event for event in events if event["type"] == "speech.start"]
        finals = [event for event in events if event["type"] == "final"]
        self.assertEqual(len(finals), 1)
        final = finals[0]
        self.assertTrue(final.get("deferred"))
        self.assertEqual(final["turnId"], starts[0]["turnId"])
        self.assertEqual(final["finalizeLatencyMs"], 120)

    def test_telemetry_fields(self):
        session, _ = self.make_session([[SpeechStart(0)]])
        session.on_audio([0.0] * 1600, now_ms=0)
        telemetry = session.telemetry()
        self.assertEqual(telemetry["processedMs"], 100.0)
        self.assertEqual(telemetry["backlogMs"], 0.0)
        self.assertEqual(telemetry["engineQueueChunks"], 0)

    def test_code_switch_slice_keeps_language_and_turn_id(self):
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
        engine.words.append((20, 1000, "Привет"))
        engine.words.append((21, 9500, "Hello"))
        engine.words.append((22, 9600, "<ru-RU>"))
        engine.words.append((23, 14000, "Бай"))
        engine._processed = 20000
        events: list[dict] = []
        for index in range(8):
            events.extend(session.on_audio([0.0] * 1600, now_ms=index * 10))
        finals = [e for e in events if e["type"] == "final"]
        starts = [e for e in events if e["type"] == "speech.start"]
        self.assertEqual(len(finals), 2)
        self.assertEqual(finals[0]["turnId"], starts[0]["turnId"])
        self.assertEqual(finals[1]["turnId"], starts[1]["turnId"])
        self.assertNotEqual(finals[0]["turnId"], finals[1]["turnId"])
        self.assertEqual(finals[1]["language"], "ru-RU")


class DurationSnapshotTests(unittest.TestCase):
    def test_snapshot_reads_only_new_durations(self):
        calls = {"n": 0}

        class FakeDur:
            def __init__(self, value):
                self.value = value

            def reshape(self, *_args):
                calls["n"] += 1
                return self

            def tolist(self):
                return [self.value]

        model = SimpleNamespace(_step_durations=[FakeDur(1), FakeDur(0)])
        engine = object.__new__(TransformersAsrEngine)
        engine._model = model
        session = SimpleNamespace(durations=None)
        engine._snapshot_durations(session)
        self.assertEqual(session.durations, [1, 0])
        self.assertEqual(calls["n"], 2)
        model._step_durations.append(FakeDur(1))
        engine._snapshot_durations(session)
        self.assertEqual(session.durations, [1, 0, 1])
        self.assertEqual(calls["n"], 3)
        # generate перезапустился — кэш сбрасывается и читает заново
        model._step_durations = [FakeDur(0)]
        engine._snapshot_durations(session)
        self.assertEqual(session.durations, [0])
        self.assertEqual(calls["n"], 4)


class JsonLogTests(unittest.TestCase):
    def test_stream_final_record_masks_text_by_default(self):
        event = {
            "type": "final", "gen": 2, "utteranceId": 3, "turnId": "a" * 32,
            "text": "hello", "startMs": 100.0, "endMs": 900.0, "durationMs": 800.0,
            "tMs": 900.0, "finalizeLatencyMs": 450, "forced": True, "deferred": True,
            "language": "ru-RU",
        }
        record = jsonlog.stream_event_record(
            event, cid="cid-1", consumer_id="voice-demo", worker=1, gen=2,
            log_text=False, mono_ms=1234,
            telemetry={"backlogMs": 12.5, "processedMs": 100.0, "engineQueueChunks": 2},
        )
        line = jsonlog.dumps(record)
        self.assertNotIn("hello", line)
        parsed = json.loads(line)
        self.assertEqual(parsed["service"], "streaming-asr")
        self.assertEqual(parsed["level"], "INFO")
        self.assertEqual(parsed["event"], "final")
        self.assertEqual(parsed["cid"], "cid-1")
        self.assertEqual(parsed["turnId"], "a" * 32)
        self.assertEqual(parsed["consumerId"], "voice-demo")
        self.assertEqual(parsed["worker"], 1)
        self.assertEqual(parsed["gen"], 2)
        self.assertEqual(parsed["utteranceId"], 3)
        self.assertEqual(parsed["textLen"], 5)
        self.assertEqual(parsed["text"], "<5 chars>")
        self.assertEqual(parsed["monoMs"], 1234)
        self.assertEqual(parsed["tMs"], 900.0)
        self.assertEqual(parsed["language"], "ru-RU")
        self.assertEqual(parsed["durationMs"], 800.0)
        self.assertEqual(parsed["finalizeLatencyMs"], 450)
        self.assertTrue(parsed["forced"])
        self.assertTrue(parsed["deferred"])
        self.assertEqual(parsed["backlogMs"], 12.5)
        self.assertEqual(parsed["processedMs"], 100.0)
        self.assertEqual(parsed["engineQueueChunks"], 2)
        self.assertRegex(parsed["ts"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")

    def test_stream_text_included_when_enabled(self):
        event = {"type": "partial", "gen": 1, "utteranceId": 1, "turnId": "b" * 32,
                 "text": "hello", "sinceSpeechStartMs": 200,
                 "sinceLastPartialMs": 100, "language": None}
        record = jsonlog.stream_event_record(
            event, cid="cid", consumer_id="c", worker=0, log_text=True,
            session_language="ru", mono_ms=10,
        )
        self.assertEqual(record["text"], "hello")
        self.assertEqual(record["language"], "ru")
        self.assertEqual(record["sinceSpeechStartMs"], 200)
        self.assertEqual(record["sinceLastPartialMs"], 100)

    def test_stream_error_record(self):
        record = jsonlog.stream_event_record(
            {"type": "error", "gen": 1, "code": "ASR_MODEL_ERROR", "message": "boom"},
            cid=None, consumer_id="c", worker=0, mono_ms=5,
        )
        self.assertEqual(record["level"], "ERROR")
        self.assertEqual(record["code"], "ASR_MODEL_ERROR")
        self.assertEqual(record["message"], "boom")
        self.assertIsNone(record["cid"])

    def test_audio_stats_gap_and_summary(self):
        stats = jsonlog.AudioStats()
        self.assertIsNone(stats.on_frame(100, 10))
        self.assertEqual(stats.on_frame(100, 50), 40)
        self.assertEqual(stats.on_frame(100, 200), 150)
        summary = stats.summary(300)
        self.assertEqual(summary, {
            "frames": 3, "bytes": 300, "maxGapMs": 150, "lastFrameAgoMs": 100,
        })

    def test_normalize_id(self):
        self.assertEqual(jsonlog.normalize_id("  abc "), "abc")
        self.assertIsNone(jsonlog.normalize_id("   "))
        self.assertIsNone(jsonlog.normalize_id(None))


class PauseGatingTests(unittest.TestCase):
    def make_session(self, script, *, pre_roll_ms=50, idle_reset_ms=5000, pause_pad=100):
        engine = GatingEngine(pause_pad=pause_pad)
        engine.start("auto")
        vad = FakeVad(script)
        config = SessionConfig(
            finalize_delay_ms=10,
            engine_wait_ms=100,
            partial_interval_ms=10_000,
            pause_gating=True,
            pre_roll_ms=pre_roll_ms,
            idle_reset_ms=idle_reset_ms,
        )
        session = SessionStateMachine(
            engine, vad, gen=1, config=config, language="auto",
        )
        return session, engine

    def test_skips_silence_replays_pre_roll_and_keeps_mapping(self):
        script = [
            [],                    # 0..1600: тишина до речи — не кормим
            [SpeechStart(1600)],   # 1600..3200: старт речи
            [SpeechEnd(3200)],     # 3200..4800: конец речи
            [], [], [], [], [], [], [],  # пауза: не кормим
            [SpeechStart(16000)],  # 16000..17600: новая речь после паузы
        ]
        session, engine = self.make_session(script, pre_roll_ms=50)
        events: list[dict] = []
        pause_pad = 100
        fed_at_pause = 2400 + 1600 + pause_pad
        for index in range(len(script)):
            events.extend(session.on_audio([0.0] * 1600, now_ms=index * 100))
            if index == 2:
                self.assertEqual(engine.total_fed, fed_at_pause)

        # 0-й чанк не ушёл; на speech.start ушёл pre-roll 800 + чанк 1600 = 2400
        self.assertEqual(engine.fed_lengths[0], 2400)
        self.assertEqual(engine.fed_lengths[1], 1600)  # чанк с speech.end
        self.assertEqual(engine.total_fed, fed_at_pause + 2400)
        self.assertEqual(engine.pad_calls, 1)
        # пауза (7 чанков) в движок не попала
        self.assertEqual(len(engine.fed_lengths), 3)  # resume + active + следующий resume
        # второй resume: pre-roll 800 + чанк 1600
        self.assertEqual(engine.fed_lengths[2], 2400)

        starts = [e for e in events if e["type"] == "speech.start"]
        ends = [e for e in events if e["type"] == "speech.end"]
        self.assertEqual(len(starts), 2)
        self.assertEqual(len(ends), 1)
        # speech.start(1600) попал в движок на позицию 800 (после 800 pre-roll)
        self.assertEqual(session.utterances[0].start_engine, 800)
        self.assertEqual(session.utterances[0].end_engine, 2400)
        # вторая речь: 800 pre-roll → start_engine = fed_at_pause + 800
        self.assertEqual(session.utterances[1].start_engine, fed_at_pause + 800)
        lifecycle = session.drain_lifecycle()
        self.assertEqual(
            [item["event"] for item in lifecycle],
            ["engine.resume", "engine.pause", "engine.resume"],
        )
        self.assertEqual(lifecycle[1]["padSamples"], pause_pad)

    def test_idle_reset_only_after_final_and_threshold(self):
        script = [
            [SpeechStart(0)],
            [SpeechEnd(1600)],
            [],  # тишина 1600
            [],  # тишина 3200
            [],  # тишина 4800 >= idle_reset 300ms
            [SpeechStart(6400)],
        ]
        session, engine = self.make_session(script, pre_roll_ms=0, idle_reset_ms=300)
        events: list[dict] = []
        for index in range(len(script)):
            events.extend(session.on_audio([0.0] * 1600, now_ms=index * 100))
            if index == 2:
                # после 2 чанков тишины reset ещё не должен сработать
                self.assertEqual(engine.reset_calls, [])

        self.assertEqual(engine.reset_calls, ["auto"])
        self.assertGreaterEqual(engine.started, 2)
        finals = [e for e in events if e["type"] == "final"]
        self.assertEqual(len(finals), 1)
        starts = [e for e in events if e["type"] == "speech.start"]
        self.assertEqual([e["utteranceId"] for e in starts], [1, 2])
        # после reset нумерация utteranceId продолжается, движок начат заново
        self.assertEqual(session.utterances[-1].id, 2)
        self.assertEqual(session.utterances[-1].start_engine, 0)
        lifecycle = session.drain_lifecycle()
        events_names = [item["event"] for item in lifecycle]
        self.assertIn("engine.idle_reset", events_names)
        reset_item = next(item for item in lifecycle if item["event"] == "engine.idle_reset")
        self.assertEqual(reset_item["language"], "auto")
        self.assertGreaterEqual(reset_item["idleMs"], 300.0)

    def test_no_idle_reset_while_speech_continues(self):
        script = [
            [SpeechStart(0)],
            [], [], [], [], [],  # длинная речь > idle_reset
            [SpeechEnd(9600)],
        ]
        session, engine = self.make_session(script, pre_roll_ms=0, idle_reset_ms=200)
        for index in range(len(script)):
            session.on_audio([0.0] * 1600, now_ms=index * 100)
        self.assertEqual(engine.reset_calls, [])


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
