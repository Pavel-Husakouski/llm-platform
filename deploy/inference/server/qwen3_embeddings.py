"""Qwen3-Embedding-0.6B (OpenVINO int8) — эмбеддинги на CPU.

Модель OpenVINO/Qwen3-Embedding-0.6B-int8-ov (уже IR, export=False). Декодер-only:
пулинг по последнему non-pad токену (EOS) + L2-нормировка, как в каноническом
Qwen3-Embedding. Динамический shape на CPU — длина контекста до 8192.

Endpoint — OpenAI-совместимый /v1/embeddings. Запускается ролью INFERENCE_ROLE=qwen3.
"""
import os
import threading
import time
from contextlib import asynccontextmanager

import numpy as np
from fastapi import FastAPI, HTTPException
from optimum.intel import OVModelForFeatureExtraction
from pydantic import BaseModel
from transformers import AutoTokenizer

MODEL_ID = os.environ.get("EMBEDDING_MODEL_ID", "OpenVINO/Qwen3-Embedding-0.6B-int8-ov")
DEVICE = os.environ.get("EMBEDDING_DEVICE", "CPU").lower()
MAX_LEN = int(os.environ.get("EMBEDDING_MAX_LEN", "8192"))

_tokenizer: AutoTokenizer | None = None
_model: OVModelForFeatureExtraction | None = None
# Токенизатор и OpenVINO InferRequest не потокобезопасны (иначе 500 "Infer Request is
# busy" под конкурентностью): сериализуем весь шаг инференса одним локом.
_lock = threading.Lock()


def load():
    global _tokenizer, _model
    t0 = time.time()
    # padding_side="left" обязателен для Qwen3-Embedding (последний токен = EOS).
    _tokenizer = AutoTokenizer.from_pretrained(MODEL_ID, padding_side="left")
    _model = OVModelForFeatureExtraction.from_pretrained(MODEL_ID, export=False, device=DEVICE)
    print(f"[qwen3-embeddings] {MODEL_ID} on {DEVICE} ready in {time.time() - t0:.1f}s", flush=True)


def last_token_pool(last_hidden_state: np.ndarray, attention_mask: np.ndarray) -> np.ndarray:
    seq_lens = attention_mask.sum(axis=1) - 1
    batch = np.arange(last_hidden_state.shape[0])
    return last_hidden_state[batch, seq_lens]


def embed_one(text: str) -> np.ndarray:
    enc = _tokenizer([text], padding=True, truncation=True, max_length=MAX_LEN, return_tensors="pt")
    out = _model(input_ids=enc["input_ids"], attention_mask=enc["attention_mask"])
    h = out.last_hidden_state
    if hasattr(h, "cpu"):
        h = h.cpu().numpy()
    h = np.asarray(h, dtype=np.float32)
    mask = enc["attention_mask"].numpy().astype(np.int64)
    pooled = last_token_pool(h, mask)
    pooled = pooled / (np.linalg.norm(pooled, axis=-1, keepdims=True) + 1e-9)
    return pooled[0].astype(np.float32)


class EmbeddingsRequest(BaseModel):
    input: str | list[str]
    model: str | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    load()
    yield


app = FastAPI(title="qwen3-embeddings-int8", lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/v1/embeddings")
def embeddings(req: EmbeddingsRequest):
    texts = [req.input] if isinstance(req.input, str) else req.input
    if not texts:
        raise HTTPException(status_code=400, detail="input is empty")
    vectors = []
    prompt_tokens = 0
    for text in texts:
        with _lock:
            prompt_tokens += len(_tokenizer.encode(text, add_special_tokens=True))
            vectors.append(embed_one(text))
    return {
        "object": "list",
        "data": [{"object": "embedding", "index": i, "embedding": v.tolist()} for i, v in enumerate(vectors)],
        "model": req.model or MODEL_ID.rsplit("/", 1)[-1],
        "usage": {"prompt_tokens": prompt_tokens, "total_tokens": prompt_tokens},
    }
