"""Эмбеддинги intfloat/multilingual-e5-base на NVIDIA CUDA (torch).

Mean-pooling по attention_mask + L2-нормировка, как в каноническом e5. Модель грузится
из HF-кэша (/cache/hf). Endpoint — OpenAI-совместимый /v1/embeddings.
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

MODEL_ID = os.environ.get("EMBEDDING_MODEL_ID", "intfloat/multilingual-e5-base")
DEVICE = os.environ.get("EMBEDDING_DEVICE", "cuda")
SEQ_LEN = int(os.environ.get("EMBEDDING_SEQ_LEN", "512"))

_tokenizer = None
_model = None
# Токенизатор и torch-инференс не потокобезопасны — сериализуем шаг одним локом (как было на NPU).
_lock = threading.Lock()


def load():
    global _tokenizer, _model
    t0 = time.time()
    _tokenizer = AutoTokenizer.from_pretrained(MODEL_ID)
    _model = AutoModel.from_pretrained(MODEL_ID).to(DEVICE).eval()
    print(f"[embeddings] {MODEL_ID} on {DEVICE} ready in {time.time() - t0:.1f}s", flush=True)


@torch.no_grad()
def embed_one(text: str) -> np.ndarray:
    enc = _tokenizer([text], padding=True, truncation=True, max_length=SEQ_LEN, return_tensors="pt")
    enc = {k: v.to(DEVICE) for k, v in enc.items()}
    h = _model(**enc).last_hidden_state  # [1, L, H]
    mask = enc["attention_mask"].unsqueeze(-1).float()  # [1, L, 1]
    pooled = (h * mask).sum(dim=1) / mask.sum(dim=1).clamp(min=1e-9)  # mean-pooling
    pooled = torch.nn.functional.normalize(pooled, p=2, dim=-1)
    return pooled[0].cpu().numpy().astype(np.float32)


class EmbeddingsRequest(BaseModel):
    input: str | list[str]
    model: str | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    load()
    yield


app = FastAPI(title="embeddings", lifespan=lifespan)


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
