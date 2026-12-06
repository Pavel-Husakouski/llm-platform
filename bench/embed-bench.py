#!/usr/bin/env python3
"""Бенчмарк эмбеддингов по длине контекста (sequential, 1 запрос в полёте).

Для каждой длины входного текста (в токенах) шлёт N последовательных запросов и
считает lat (avg/p50/p95/max) + однопоточную пропускную способность req/s = 1/avg.
Реальное число токенов берёт из usage.prompt_tokens ответа. Без конкурентности —
чтобы не валить поды (у CPU-моделей нет потокобезопасного инференса, а liveness
на длинных входах убивает под).

Только stdlib. Перед запуском подними port-forward'ы (см. команды в конце).
"""
import json
import statistics
import time
import urllib.request

ENDPOINTS = {
    "e5-base (TEI CPU)":   {"url": "http://localhost:18080/v1/embeddings", "model": "intfloat/multilingual-e5-base", "max_len": 512},
    "e5-base (NPU)":       {"url": "http://localhost:18081/v1/embeddings", "model": "multilingual-e5-base", "max_len": 512},
    "bge-m3 (TEI CPU)":    {"url": "http://localhost:18082/v1/embeddings", "model": "BAAI/bge-m3", "max_len": 8192},
    "qwen3-int8 (OV CPU)": {"url": "http://localhost:18083/v1/embeddings", "model": "Qwen3-Embedding-0.6B-int8-ov", "max_len": 8192},
}
LENGTHS = [128, 512, 1024, 2048, 4096, 8192]
# число последовательных замеров на длину: меньше на длинных (медленно)
N_SEQ = {128: 12, 512: 8, 1024: 5, 2048: 3, 4096: 2, 8192: 1}

_WORDS = (
    "the quick brown fox jumps over lazy dog model benchmark document "
    "index retrieval embedding context language multilingual token vector"
).split()
_TEXTS = {}


def make_text(target_tokens: int) -> str:
    return " ".join(_WORDS[i % len(_WORDS)] for i in range(target_tokens))


def embed_once(url: str, model: str, text: str):
    body = json.dumps({"input": [text], "model": model}).encode()
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=600) as resp:
        data = json.loads(resp.read())
    dt = time.perf_counter() - t0
    dim = len(data["data"][0]["embedding"])
    tokens = data.get("usage", {}).get("prompt_tokens", 0)
    return dt, tokens, dim


def pct(xs, p):
    if not xs:
        return float("nan")
    xs = sorted(xs)
    k = (len(xs) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def main():
    print("=" * 92)
    print("embed-bench: sequential latency + single-stream throughput (req/s = 1/avg)")
    print("=" * 92)
    for name, cfg in ENDPOINTS.items():
        url, model, max_len = cfg["url"], cfg["model"], cfg["max_len"]
        print(f"\n### {name}  ({model}, max {max_len})")
        for target in LENGTHS:
            if target > max_len:
                continue
            text = _TEXTS.setdefault(target, make_text(target))
            n = N_SEQ[target]
            lats = []
            dim = None
            tokens = None
            try:
                for _ in range(n):
                    dt, tk, d = embed_once(url, model, text)
                    lats.append(dt)
                    dim, tokens = d, tk
            except Exception as exc:
                print(f"  [{target:>5}] FAILED after {len(lats)} req: {exc}")
                continue
            avg = statistics.mean(lats)
            print(
                f"  [{tokens:>5} tok / dim {dim}] n={n} "
                f"avg {avg*1000:8.1f}ms  p50 {pct(lats,0.5)*1000:8.1f}ms  "
                f"p95 {pct(lats,0.95)*1000:8.1f}ms  max {max(lats)*1000:8.1f}ms  "
                f"~{1/avg:5.1f} req/s"
            )
    print("\nГотово.")


if __name__ == "__main__":
    main()
