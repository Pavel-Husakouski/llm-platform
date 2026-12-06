"""Единый serving-образ для трёх ролей инференса.

Роль задаёт переменная INFERENCE_ROLE:
  - embeddings     -> /v1/embeddings  (e5-base на NPU)
  - qwen3          -> /v1/embeddings  (Qwen3-Embedding-0.6B int8 на CPU)
  - transcription  -> /v1/audio/transcriptions (Whisper на iGPU)
"""
import os

role = os.environ.get("INFERENCE_ROLE", "embeddings")

if role == "embeddings":
    from embeddings import app  # noqa: F401
elif role == "qwen3":
    from qwen3_embeddings import app  # noqa: F401
elif role == "transcription":
    from transcription import app  # noqa: F401
else:
    raise SystemExit(f"unknown INFERENCE_ROLE={role!r} (embeddings|qwen3|transcription)")
