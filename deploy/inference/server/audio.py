"""Декодирование загруженного аудио в 16 kHz mono float32 через ffmpeg."""

import subprocess

import numpy as np


def decode_audio(data: bytes) -> np.ndarray:
    """bytes -> np.float32 (16 kHz, mono). Поднимает subprocess.CalledProcessError на ошибке."""
    proc = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-i", "pipe:0",
            "-f", "f32le", "-ac", "1", "-ar", "16000",
            "pipe:1",
        ],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return np.frombuffer(proc.stdout, dtype=np.float32)
