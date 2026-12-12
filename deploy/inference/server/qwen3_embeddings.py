"""Qwen3-Embedding-0.6B на NVIDIA CUDA (torch fp16) — эмбеддинги платформы.

Декодер-only: пулинг по последнему non-pad токену (EOS) + L2-нормировка, как в каноническом
Qwen3-Embedding. Динамический shape — длина контекста до 8192. Модель из HF-кэша.
"""
import os
import threading
import time
from contextlib import asynccontextmanager

import numpy as np
import torch
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from transformers import AutoModel, AutoTokenizer

MODEL_ID = os.environ.get("EMBEDDING_MODEL_ID", "Qwen/Qwen3-Embedding-0.6B")
DEVICE = os.environ.get("EMBEDDING_DEVICE", "cuda")
MAX_LEN = int(os.environ.get("EMBEDDING_MAX_LEN", "8192"))

_tokenizer = None
_model = None
_lock = threading.Lock()


def load():
    global _tokenizer, _model
    t0 = time.time()
    # padding_side="left" обязателен для Qwen3-Embedding (последний токен = EOS).
    _tokenizer = AutoTokenizer.from_pretrained(MODEL_ID, padding_side="left")
    _model = AutoModel.from_pretrained(MODEL_ID, torch_dtype=torch.float16).to(DEVICE).eval()
    print(f"[qwen3-embeddings] {MODEL_ID} on {DEVICE} ready in {time.time() - t0:.1f}s", flush=True)


@torch.no_grad()
def embed_one(text: str) -> np.ndarray:
    enc = _tokenizer([text], padding=True, truncation=True, max_length=MAX_LEN, return_tensors="pt")
    enc = {k: v.to(DEVICE) for k, v in enc.items()}
    h = _model(**enc).last_hidden_state  # [1, L, H]
    seq_lens = enc["attention_mask"].sum(dim=1) - 1  # [1] — индекс последнего non-pad токена
    pooled = h[0, int(seq_lens[0].item())]  # [H]
    pooled = torch.nn.functional.normalize(pooled, p=2, dim=-1)
    return pooled.cpu().numpy().astype(np.float32)


class EmbeddingsRequest(BaseModel):
    input: str | list[str]
    model: str | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    load()
    yield


app = FastAPI(title="qwen3-embeddings", lifespan=lifespan)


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
