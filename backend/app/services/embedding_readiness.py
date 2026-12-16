"""Bounded, on-demand readiness checks for the free embedding service.

An actual analysis starts one readiness check while extracting its tender.
Never run periodic keep-alives, never send credentials to the health endpoint,
and never treat a cold or unavailable semantic service as a qualification gap.
"""
from __future__ import annotations

import asyncio
import logging
from time import monotonic
from typing import Any

import httpx

logger = logging.getLogger(__name__)
TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504}


async def wait_for_embedding_service(
    url: str, model: str, *, budget_seconds: float = 120.0,
) -> dict[str, Any]:
    started = monotonic()
    attempts = 0
    state = "unavailable"
    try:
        async with asyncio.timeout(budget_seconds):
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
                while True:
                    attempts += 1
                    try:
                        response = await client.get(url.rstrip("/") + "/health")
                        if response.status_code == 200:
                            body = response.json()
                            if body.get("status") == "ok" and body.get("model") == model:
                                state = "ready"
                                break
                            if body.get("status") == "ok":
                                state = "model_mismatch"
                                break
                        elif response.status_code not in TRANSIENT_STATUS:
                            state = "rejected"
                            break
                    except (httpx.TransportError, ValueError, AttributeError):
                        pass
                    await asyncio.sleep(3.0)
    except TimeoutError:
        state = "timeout"
    except Exception as exc:
        logger.warning("Embedding readiness failed: error_type=%s", type(exc).__name__)
    report = {
        "status": state,
        "attempts": attempts,
        "elapsed_seconds": round(monotonic() - started, 3),
    }
    logger.info(
        "Embedding readiness: status=%s attempts=%s elapsed_seconds=%s",
        state, attempts, report["elapsed_seconds"],
    )
    return report


def permanent_query_failure(exc: Exception) -> bool:
    """A transient query failure must not disable semantic retrieval for later roles."""
    return (
        isinstance(exc, httpx.HTTPStatusError)
        and exc.response.status_code in {401, 403, 404}
    ) or (
        isinstance(exc, ValueError) and "model mismatch" in str(exc).lower()
    )
