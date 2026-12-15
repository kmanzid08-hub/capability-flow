"""Bounded, authenticated INT8 CPU inference without evidence persistence."""
import os
import hashlib
import secrets
import threading
from contextlib import asynccontextmanager

import numpy as np
import onnxruntime as ort
from fastapi import FastAPI, Header, HTTPException
from huggingface_hub import hf_hub_download
from pydantic import BaseModel, Field
from tokenizers import Tokenizer

MODEL = "Xenova/multilingual-e5-small"
REVISION = "761b726dd34fb83930e26aab4e9ac3899aa1fa78"
MODEL_ID = MODEL + ":onnx-int8-mean-v3"
TOKEN = os.environ.get("RAG_SHARED_TOKEN") or os.environ["EMBEDDING_SERVICE_TOKEN"]
LOCK = threading.Lock()

@asynccontextmanager
async def lifespan(app: FastAPI):
    tokenizer_path = hf_hub_download(MODEL, "tokenizer.json", revision=REVISION)
    model_path = hf_hub_download(MODEL, "onnx/model_quantized.onnx", revision=REVISION)
    with open(model_path, "rb") as artifact:
        if hashlib.file_digest(artifact, "sha256").hexdigest() != (
            "f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193"
        ):
            raise RuntimeError("Unexpected quantized model checksum")
    tokenizer = Tokenizer.from_file(tokenizer_path)
    tokenizer.enable_truncation(max_length=512)
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    options.enable_cpu_mem_arena = False
    options.enable_mem_pattern = False
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
    app.state.tokenizer = tokenizer
    app.state.session = ort.InferenceSession(
        model_path, sess_options=options, providers=["CPUExecutionProvider"],
    )
    # Verify actual inference before accepting traffic.
    query = np.array(encode(app, "query: financial audit"))
    relevant = np.array(encode(app, "passage: audit financier et comptabilite"))
    unrelated = np.array(encode(app, "passage: tropical fruit gardening"))
    if float(query @ relevant) <= float(query @ unrelated):
        raise RuntimeError("Multilingual retrieval smoke test failed")
    yield

app = FastAPI(lifespan=lifespan)

def encode(app: FastAPI, text: str) -> list[float]:
    encoded = app.state.tokenizer.encode(text)
    inputs = {
        "input_ids": np.array([encoded.ids], dtype=np.int64),
        "attention_mask": np.array([encoded.attention_mask], dtype=np.int64),
        "token_type_ids": np.array([encoded.type_ids], dtype=np.int64),
    }
    session = app.state.session
    outputs = session.run(None, {i.name: inputs[i.name] for i in session.get_inputs()})
    hidden = outputs[0]
    mask = inputs["attention_mask"][..., None]
    vector = (hidden * mask).sum(axis=1)[0] / max(1, int(mask.sum()))
    norm = float(np.linalg.norm(vector))
    if vector.shape != (384,) or not np.isfinite(vector).all() or norm <= 0:
        raise HTTPException(503, "Invalid embedding")
    return (vector / norm).tolist() + [0.0] * 1152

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
    with LOCK:
        vectors = [encode(app, prefix + t) for t in body.input]
    return {"model": MODEL_ID, "embeddings": vectors}
