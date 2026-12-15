"""Run with python embedding-service/smoke_test.py after installing requirements."""
import math
import os
import secrets

from fastapi.testclient import TestClient

os.environ["RAG_SHARED_TOKEN"] = secrets.token_urlsafe(32)

from server import app  # noqa: E402


def main():
    with TestClient(app) as client:
        model = client.get("/health").json()["model"]
        payload = {
            "model": model,
            "task": "RETRIEVAL_DOCUMENT",
            "input": ["audit financier et comptabilite", "tropical fruit gardening"],
        }
        assert client.post("/embed", json=payload).status_code == 401
        headers = {"Authorization": "Bearer " + os.environ["RAG_SHARED_TOKEN"]}
        assert client.post(
            "/embed", json={**payload, "model": "wrong"}, headers=headers,
        ).status_code == 400
        response = client.post("/embed", json=payload, headers=headers)
        response.raise_for_status()
        assert response.json()["model"] == model
        vectors = response.json()["embeddings"]
        assert len(vectors) == 2
        response = client.post(
            "/embed",
            json={**payload, "task": "RETRIEVAL_QUERY",
                  "input": ["financial audit and accounting"]},
            headers=headers,
        )
        response.raise_for_status()
        query = response.json()["embeddings"][0]
        assert all(
            len(v) == 1536 and all(math.isfinite(x) for x in v)
            and math.isclose(sum(x*x for x in v), 1.0, abs_tol=1e-5)
            for v in [query, *vectors]
        )
        assert sum(a*b for a, b in zip(query, vectors[0])) > sum(
            a*b for a, b in zip(query, vectors[1])
        )
        # Check a complete production-sized batch, preserving input order.
        batch = payload["input"] * 50
        response = client.post(
            "/embed", json={**payload, "input": batch}, headers=headers,
        )
        response.raise_for_status()
        assert response.json()["embeddings"] == vectors * 50
        print("Authentication, model identity, vector dimensions, normalization, "
              "multilingual ranking and 100-record batch smoke test passed")


if __name__ == "__main__":
    main()
