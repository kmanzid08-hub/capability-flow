"""Authenticated low-memory multilingual static embedding service."""
import os

# Set before importing numerical or Hugging Face libraries.
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("RAYON_NUM_THREADS", "1")

import logging
import secrets
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import numpy as np
from fastapi import FastAPI, Header, HTTPException
from huggingface_hub import snapshot_download
from model2vec import StaticModel
from pydantic import BaseModel, Field

MODEL = "minishlab/blink-multilingual-64M-int8"
TOKEN = os.environ.get("RAG_SHARED_TOKEN") or os.environ["EMBEDDING_SERVICE_TOKEN"]
LOCK = threading.Lock()
logger = logging.getLogger("uvicorn.error")

def encode(app: FastAPI, texts: list[str]) -> list[list[float]]:
    # Static embeddings use the same representation for queries and documents.
    rows = np.asarray(app.state.encoder.encode(texts), dtype=np.float32)
    if rows.shape != (len(texts), 256) or not np.isfinite(rows).all():
        raise HTTPException(503, "Invalid embedding")
    norms = np.linalg.norm(rows, axis=1, keepdims=True)
    if (norms <= 0).any():
        raise HTTPException(422, "Input has no representable tokens")
    return np.pad(rows / norms, ((0, 0), (0, 1280))).tolist()

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Loading multilingual static INT8 model")
    path = Path(snapshot_download(
        MODEL,
        revision=os.environ.get("RAG_MODEL_REVISION", "main"),
        allow_patterns=["*.json", "*.safetensors", "*.txt", "*.model"],
    ))
    app.state.model_id = MODEL + "@" + path.name + ":model2vec-0.13.0-v1"
    app.state.encoder = StaticModel.from_pretrained(path)
    query, relevant, unrelated = np.asarray(encode(app, [
        "financial audit and accounting",
        "audit financier et comptabilite",
        "tropical fruit gardening",
    ]))
    if float(query @ relevant) <= float(query @ unrelated):
        raise RuntimeError("Multilingual retrieval smoke test failed")
    logger.info("Embedding model ready: %s; multilingual smoke test passed", app.state.model_id)
    yield

app = FastAPI(lifespan=lifespan)

class Request(BaseModel):
    model: str
    input: list[str] = Field(min_length=1, max_length=100)
    task: str

@app.get("/health")
def health():
    return {"status": "ok", "model": app.state.model_id}

@app.post("/embed")
def embed(body: Request, authorization: str = Header(default="")):
    if not secrets.compare_digest(authorization, "Bearer " + TOKEN):
        raise HTTPException(401, "Unauthorized")
    if body.model != app.state.model_id or body.task not in {
        "RETRIEVAL_QUERY", "RETRIEVAL_DOCUMENT",
    }:
        raise HTTPException(400, "Unsupported model or task")
    if any(not t.strip() or len(t) > 8000 for t in body.input):
        raise HTTPException(400, "Invalid input")
    with LOCK:
        vectors = []
        for offset in range(0, len(body.input), 8):
            vectors.extend(encode(app, body.input[offset:offset + 8]))
    return {"model": app.state.model_id, "embeddings": vectors}
