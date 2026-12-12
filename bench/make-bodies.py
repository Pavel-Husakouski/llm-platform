#!/usr/bin/env python3
"""Собирает тела запросов для bombardier-бенчмарка (sequential, -c 1).

Генерирует в bench/bodies/:
  - embed_<role>_<words>.json  — JSON для /v1/embeddings (input из ~N слов ~= N токенов)
  - audio-multipart.bin        — multipart/form-data с jfk.wav для /v1/audio/*

Только stdlib. Словарный текст детерминированный (повторяющаяся фраза), ~1 слово = ~1 токен.
"""
import json
import pathlib

BODIES = pathlib.Path(__file__).parent / "bodies"
SAMPLES = pathlib.Path(__file__).parent / "samples"
BOUNDARY = "BENCHBOUNDARY42"

_WORDS = (
    "the quick brown fox jumps over lazy dog model benchmark document "
    "index retrieval embedding context language multilingual token vector "
    "simple test input text for latency measurement server response"
).split()


def make_text(words: int) -> str:
    return " ".join(_WORDS[i % len(_WORDS)] for i in range(words))


def write_json(name: str, role: str, words: int):
    text = make_text(words)
    body = {"input": [text], "model": name}
    (BODIES / f"embed_{role}_{words}.json").write_bytes(
        json.dumps(body).encode()
    )


def write_multipart():
    wav = (SAMPLES / "jfk.wav").read_bytes()
    pre = (
        f"--{BOUNDARY}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="jfk.wav"\r\n'
        f"Content-Type: audio/wav\r\n"
        f"\r\n"
    ).encode()
    post = f"\r\n--{BOUNDARY}--\r\n".encode()
    (BODIES / "audio-multipart.bin").write_bytes(pre + wav + post)


def main():
    BODIES.mkdir(exist_ok=True)
    # e5-base: потолок SEQ_LEN=512, берём ~200 и ~512 токенов
    write_json("e5-base", "e5", 200)
    write_json("e5-base", "e5", 512)
    # qwen3: динамический shape до 8192 — ~200/512/2048 токенов
    write_json("qwen3-0.6b", "qwen3", 200)
    write_json("qwen3-0.6b", "qwen3", 512)
    write_json("qwen3-0.6b", "qwen3", 2048)
    # один multipart-боди под whisper / parakeet / lid
    write_multipart()
    for p in sorted(BODIES.iterdir()):
        print(f"{p.name:32s} {p.stat().st_size:>9,} bytes")


if __name__ == "__main__":
    main()
