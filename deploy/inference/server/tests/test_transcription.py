"""Unit-тесты transcription-хелперов и endpoint-логики без Whisper/ffmpeg.

Запуск из корня репозитория:
    python3 deploy/inference/server/tests/test_transcription.py -v

Тяжёлые зависимости (faster_whisper/fastapi/lid_model/audio) подменяются
заглушками до импорта transcription.py, поэтому GPU/модели не нужны.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import sys
import types
import unittest

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SERVER_DIR)

import jsonlog  # noqa: E402


class FakeHTTPException(Exception):
    def __init__(self, status_code: int = 500, detail=None, headers=None):
        self.status_code = status_code
        self.detail = detail
        self.headers = headers or {}
        super().__init__(detail)


class FakeResponse:
    def __init__(self):
        self.headers: dict[str, str] = {}


class FakeFastAPI:
    def __init__(self, *args, **kwargs):
        pass

    def get(self, *args, **kwargs):
        return lambda fn: fn

    def post(self, *args, **kwargs):
        return lambda fn: fn


class FakeUploadFile:
    def __init__(self, data: bytes):
        self.file = io.BytesIO(data)


def _install_stubs() -> None:
    fastapi = types.ModuleType("fastapi")
    fastapi.FastAPI = FakeFastAPI
    fastapi.HTTPException = FakeHTTPException
    fastapi.File = lambda default=None, **kw: default
    fastapi.Form = lambda default=None, **kw: default
    fastapi.Header = lambda default=None, **kw: default
    fastapi.Response = FakeResponse
    fastapi.UploadFile = FakeUploadFile
    sys.modules["fastapi"] = fastapi

    faster_whisper = types.ModuleType("faster_whisper")

    class WhisperModel:
        def __init__(self, *args, **kwargs):
            raise AssertionError("WhisperModel не должен грузиться в unit-тестах")

    faster_whisper.WhisperModel = WhisperModel
    sys.modules["faster_whisper"] = faster_whisper

    lid_model = types.ModuleType("lid_model")
    lid_model.detect_result = None
    lid_model.load_called = False

    def load():
        lid_model.load_called = True

    def detect_whisper_language(audio):
        return lid_model.detect_result

    lid_model.load = load
    lid_model.detect_whisper_language = detect_whisper_language
    sys.modules["lid_model"] = lid_model

    audio = types.ModuleType("audio")
    audio.decode_result = None
    audio.decode_error = None

    def decode_audio(data):
        if audio.decode_error is not None:
            raise audio.decode_error
        return audio.decode_result

    audio.decode_audio = decode_audio
    sys.modules["audio"] = audio


_install_stubs()
import transcription  # noqa: E402
import audio as audio_stub  # noqa: E402
import lid_model as lid_stub  # noqa: E402


class FakeAudio:
    def __init__(self, size: int):
        self.size = size


class FakeSegment:
    def __init__(self, text: str):
        self.text = text


class FakeModel:
    def __init__(self):
        self.calls: list[dict] = []
        self.segments = [" hello ", " world "]
        self.error: Exception | None = None

    def transcribe(self, audio, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return [FakeSegment(text) for text in self.segments], None


class CaptureHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())

    def records(self) -> list[dict]:
        return [json.loads(line) for line in self.lines]


class TranscriptionTests(unittest.TestCase):
    def setUp(self):
        self.model = FakeModel()
        transcription._model = self.model
        audio_stub.decode_error = None
        audio_stub.decode_result = FakeAudio(16_000)
        lid_stub.detect_result = None
        self.response = FakeResponse()
        self.capture = CaptureHandler()
        self._handlers = list(transcription.log.handlers)
        transcription.log.handlers = [self.capture]
        transcription.log.setLevel(logging.INFO)

    def tearDown(self):
        transcription.log.handlers = self._handlers

    def call(self, **overrides):
        params = {
            "response": self.response,
            "file": FakeUploadFile(b"RIFF...."),
            "model": "whisper-large-v3-turbo",
            "language": "ru",
            "x_correlation_id": "  cid-1  ",
            "x_request_id": "cid-1#u1",
        }
        params.update(overrides)
        return transcription.transcribe(**params)

    def test_success_request_log_fields_and_no_text(self):
        result = self.call()
        self.assertEqual(result, {"text": "hello  world"})
        records = self.capture.records()
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["service"], "transcription")
        self.assertEqual(rec["level"], "INFO")
        self.assertEqual(rec["event"], "transcription_request")
        self.assertEqual(rec["cid"], "cid-1")
        self.assertEqual(rec["requestId"], "cid-1#u1")
        self.assertEqual(rec["turnId"], "cid-1#u1")
        expected_trace_id = hashlib.sha256(b"cid-1#u1").hexdigest()[:32]
        self.assertEqual(rec["traceId"], expected_trace_id)
        self.assertEqual(self.response.headers.get("X-Turn-Id"), expected_trace_id)
        self.assertEqual(rec["model"], "whisper-large-v3-turbo")
        self.assertEqual(rec["bytes"], len(b"RIFF...."))
        self.assertEqual(rec["audioMs"], 1000.0)
        self.assertEqual(rec["languageRequested"], "ru")
        self.assertEqual(rec["languageEffective"], "ru")
        self.assertEqual(rec["textLen"], len("hello  world"))
        self.assertEqual(rec["status"], 200)
        for key in ("decodeMs", "transcribeMs", "totalMs"):
            self.assertIsInstance(rec[key], (int, float))
        self.assertRegex(rec["ts"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
        self.assertNotIn("hello", self.capture.lines[0])
        self.assertEqual(self.model.calls[0]["language"], "ru")

    def test_missing_headers_logged_as_null(self):
        self.call(x_correlation_id=None, x_request_id=None)
        rec = self.capture.records()[0]
        self.assertIsNone(rec["cid"])
        self.assertIsNone(rec["requestId"])
        self.assertIsNone(rec["turnId"])
        self.assertIsNone(rec["traceId"])
        self.assertNotIn("X-Turn-Id", self.response.headers)

    def test_blank_header_normalized_to_null(self):
        self.call(x_correlation_id="   ", x_request_id="")
        rec = self.capture.records()[0]
        self.assertIsNone(rec["cid"])
        self.assertIsNone(rec["requestId"])
        self.assertIsNone(rec["traceId"])
        self.assertNotIn("X-Turn-Id", self.response.headers)

    def test_32hex_turn_id_passed_through_lowercase(self):
        raw = "ABCDEF0123456789ABCDEF0123456789"
        self.call(x_request_id=raw)
        rec = self.capture.records()[0]
        self.assertEqual(rec["turnId"], raw)
        self.assertEqual(rec["traceId"], raw.lower())
        self.assertEqual(self.response.headers.get("X-Turn-Id"), raw.lower())

    def test_missing_request_id_derives_trace_id_from_cid(self):
        self.call(x_request_id=None, x_correlation_id="cid-1")
        rec = self.capture.records()[0]
        expected = hashlib.sha256(b"cid-1").hexdigest()[:32]
        self.assertEqual(rec["traceId"], expected)
        self.assertEqual(self.response.headers.get("X-Turn-Id"), expected)

    def test_auto_language_uses_lid(self):
        lid_stub.detect_result = "en"
        self.call(language="auto")
        rec = self.capture.records()[0]
        self.assertEqual(rec["languageRequested"], "auto")
        self.assertEqual(rec["languageEffective"], "en")
        self.assertEqual(self.model.calls[0]["language"], "en")

    def test_decode_error_events_and_http_exception(self):
        audio_stub.decode_error = RuntimeError("bad format")
        with self.assertRaises(FakeHTTPException) as ctx:
            self.call()
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("X-Turn-Id", ctx.exception.headers)
        records = self.capture.records()
        events = [rec["event"] for rec in records]
        self.assertEqual(events, ["transcription_error", "transcription_request"])
        err, req = records
        self.assertEqual(err["traceId"], req["traceId"])
        self.assertEqual(err["level"], "ERROR")
        self.assertEqual(err["status"], 400)
        self.assertIn("bad format", err["error"])
        self.assertIn("decodeMs", err)
        self.assertNotIn("transcribeMs", err)
        self.assertEqual(err["cid"], "cid-1")
        self.assertEqual(req["status"], 400)
        self.assertEqual(req["textLen"], 0)
        self.assertEqual(self.model.calls, [])

    def test_empty_audio_error(self):
        audio_stub.decode_result = FakeAudio(0)
        with self.assertRaises(FakeHTTPException) as ctx:
            self.call()
        self.assertEqual(ctx.exception.status_code, 400)
        records = self.capture.records()
        self.assertEqual([r["event"] for r in records], ["transcription_error", "transcription_request"])
        self.assertEqual(records[0]["error"], "empty audio")
        self.assertEqual(records[0]["status"], 400)
        self.assertEqual(self.model.calls, [])

    def test_model_exception_logged(self):
        self.model.error = RuntimeError("cuda oom")
        with self.assertRaises(FakeHTTPException) as ctx:
            self.call()
        self.assertEqual(ctx.exception.status_code, 500)
        records = self.capture.records()
        self.assertEqual([r["event"] for r in records], ["transcription_error", "transcription_request"])
        err, req = records
        self.assertEqual(err["status"], 500)
        self.assertIn("cuda oom", err["error"])
        self.assertIn("transcribeMs", err)
        self.assertIn("decodeMs", err)
        self.assertEqual(req["status"], 500)
        self.assertEqual(req["textLen"], 0)


class TranscriptionRecordTests(unittest.TestCase):
    def test_record_format(self):
        rec = jsonlog.transcription_request_record(
            cid="c", request_id="r", model="m", nbytes=10, audio_ms=5.0,
            decode_ms=1.0, transcribe_ms=2.0, total_ms=3.0,
            language_requested="auto", language_effective="en", text_len=7,
            status=200, trace_id="f" * 32, ts="2026-12-15T00:00:00.000Z",
        )
        self.assertEqual(
            list(rec)[:4], ["ts", "service", "level", "event"],
        )
        self.assertEqual(rec["ts"], "2026-12-15T00:00:00.000Z")
        self.assertEqual(rec["service"], "transcription")
        self.assertEqual(rec["event"], "transcription_request")
        self.assertEqual(rec["requestId"], "r")
        self.assertEqual(rec["turnId"], "r")
        self.assertEqual(rec["traceId"], "f" * 32)
        self.assertEqual(rec["textLen"], 7)
        self.assertEqual(rec["status"], 200)
        err = jsonlog.transcription_error_record(
            cid=None, request_id=None, model="m", nbytes=0, status=400,
            error="empty audio", decode_ms=2.5, trace_id="e" * 32,
        )
        self.assertEqual(err["level"], "ERROR")
        self.assertEqual(err["event"], "transcription_error")
        self.assertEqual(err["decodeMs"], 2.5)
        self.assertEqual(err["traceId"], "e" * 32)
        self.assertNotIn("transcribeMs", err)

    def test_otel_trace_id(self):
        self.assertIsNone(jsonlog.otel_trace_id(None, None))
        self.assertEqual(jsonlog.otel_trace_id("A" * 32), "a" * 32)
        self.assertEqual(
            jsonlog.otel_trace_id("cid-1#u1"),
            hashlib.sha256(b"cid-1#u1").hexdigest()[:32],
        )
        self.assertEqual(
            jsonlog.otel_trace_id(None, "cid-1"),
            hashlib.sha256(b"cid-1").hexdigest()[:32],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
