"""Эмбеддинги intfloat/multilingual-e5-base на Intel NPU.

NPU требует статические входные shape, поэтому batch=1 и sequence_length фиксирован
(по умолчанию 512 — максимум модели). Mean-pooling по attention_mask + L2-нормировка,
как в каноническом использовании e5. Endpoint — OpenAI-совместимый /v1/embeddings.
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

MODEL_PATH = os.environ.get("EMBEDDING_MODEL_PATH", "/models/multilingual-e5-base")
SEQ_LEN = int(os.environ.get("EMBEDDING_SEQ_LEN", "512"))
DEVICE = os.environ.get("EMBEDDING_DEVICE", "NPU").lower()

_tokenizer: AutoTokenizer | None = None
_model: OVModelForFeatureExtraction | None = None
# Токенизатор (padding/truncation мутируют его состояние) и OpenVINO InferRequest не
# потокобезопасны — сериализуем весь шаг инференса одним локом (NPU batch=1, по одному).
_lock = threading.Lock()


def load():
    global _tokenizer, _model
    t0 = time.time()
    _tokenizer = AutoTokenizer.from_pretrained(MODEL_PATH)
    _model = OVModelForFeatureExtraction.from_pretrained(
        MODEL_PATH, compile=False, device=DEVICE
    )
    _model.reshape(batch_size=1, sequence_length=SEQ_LEN)
    _model.compile()
    print(f"[embeddings] {MODEL_PATH} on {DEVICE} ready in {time.time() - t0:.1f}s", flush=True)


def embed_one(text: str) -> np.ndarray:
    enc = _tokenizer(
        [text],
        padding="max_length",
        truncation=True,
        max_length=SEQ_LEN,
        return_tensors="pt",
    )
    out = _model(
        input_ids=enc["input_ids"],
        attention_mask=enc["attention_mask"],
        token_type_ids=enc.get("token_type_ids"),
    )
    h = out.last_hidden_state
    if hasattr(h, "cpu"):  # torch tensor -> numpy
        h = h.cpu().numpy()
    h = np.asarray(h, dtype=np.float32)

    mask = enc["attention_mask"][..., None].cpu().numpy().astype(np.float32)
    pooled = (h * mask).sum(axis=1) / (mask.sum(axis=1) + 1e-9)
    pooled = pooled / (np.linalg.norm(pooled, axis=-1, keepdims=True) + 1e-9)
    return pooled[0].astype(np.float32)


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
        # Весь шаг (токенизатор + NPU forward) под одним локом — оба не потокобезопасны.
        with _lock:
            prompt_tokens += len(_tokenizer.encode(text, add_special_tokens=True))
            vectors.append(embed_one(text))

    return {
        "object": "list",
        "data": [
            {"object": "embedding", "index": i, "embedding": v.tolist()}
            for i, v in enumerate(vectors)
        ],
        "model": req.model or MODEL_PATH.rsplit("/", 1)[-1],
        "usage": {"prompt_tokens": prompt_tokens, "total_tokens": prompt_tokens},
    }
