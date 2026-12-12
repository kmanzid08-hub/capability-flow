"""Authenticated CPU inference service; no evidence persistence."""
import math
import os
import secrets
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException
from fastembed import TextEmbedding
from fastembed.common.model_description import ModelSource, PoolingType
from pydantic import BaseModel, Field

MODEL = "intfloat/multilingual-e5-small"
MODEL_ID = MODEL + ":onnx-mean-normalized-v1"
TOKEN = os.environ["EMBEDDING_SERVICE_TOKEN"]

@asynccontextmanager
async def lifespan(app: FastAPI):
    if not any(m["model"] == MODEL for m in TextEmbedding.list_supported_models()):
        TextEmbedding.add_custom_model(
            model=MODEL, pooling=PoolingType.MEAN, normalization=True,
            sources=ModelSource(hf=MODEL), dim=384,
            model_file="onnx/model.onnx",
        )
    app.state.encoder = TextEmbedding(model_name=MODEL, threads=1)
    yield

app = FastAPI(lifespan=lifespan)

class Request(BaseModel):
    model: str
    input: list[str] = Field(min_length=1, max_length=100)
    task: str

@app.get("/health")
def health():
    return {"status": "ok", "model": MODEL_ID}

@app.post("/embed")
def embed(body: Request, authorization: str = Header(default="")):
    if not secrets.compare_digest(authorization, "Bearer " + TOKEN):
        raise HTTPException(401, "Unauthorized")
    if body.model != MODEL_ID or body.task not in {"RETRIEVAL_QUERY", "RETRIEVAL_DOCUMENT"}:
        raise HTTPException(400, "Unsupported model or task")
    if any(not t.strip() or len(t) > 8000 for t in body.input):
        raise HTTPException(400, "Invalid input")
    prefix = "query: " if body.task == "RETRIEVAL_QUERY" else "passage: "
    vectors = []
    for row in app.state.encoder.embed([prefix + t for t in body.input], batch_size=8):
        v = row.tolist()
        if len(v) != 384 or not all(math.isfinite(x) for x in v) or not any(v):
            raise HTTPException(503, "Invalid embedding")
        # Zero padding preserves cosine similarity in the existing vector(1536) schema.
        vectors.append(v + [0.0] * 1152)
    return {"model": MODEL_ID, "embeddings": vectors}
