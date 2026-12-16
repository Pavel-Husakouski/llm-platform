"""Единый serving-образ для ролей инференса.

Роль задаёт переменная INFERENCE_ROLE:
  - embeddings     -> /v1/embeddings  (e5-base на CUDA)
  - qwen3          -> /v1/embeddings  (Qwen3-Embedding-0.6B на CUDA)
  - transcription  -> /v1/audio/transcriptions (Whisper-large-v3 CT2 на CUDA)
  - parakeet       -> /v1/audio/transcriptions (Parakeet-TDT-0.6B-v3 на CUDA, bf16)
  - lid            -> /v1/audio/language (VoxLingua107 ECAPA-TDNN на CPU)
  - streaming      -> /v1/stream (Nemotron streaming ASR + Silero VAD, WS)
"""
import os

role = os.environ.get("INFERENCE_ROLE", "embeddings")

if role == "embeddings":
    from embeddings import app  # noqa: F401
elif role == "qwen3":
    from qwen3_embeddings import app  # noqa: F401
elif role == "transcription":
    from transcription import app  # noqa: F401
elif role == "parakeet":
    from parakeet import app  # noqa: F401
elif role == "lid":
    from lid import app  # noqa: F401
elif role == "streaming":
    from streaming import app  # noqa: F401
else:
    raise SystemExit(
        f"unknown INFERENCE_ROLE={role!r} "
        "(embeddings|qwen3|transcription|parakeet|lid|streaming)"
    )
