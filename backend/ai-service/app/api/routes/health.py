from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Request, Response

router = APIRouter(tags=["Health"])

Check = Callable[[], Awaitable[None]]


@router.get("/healthz", summary="Liveness")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz", summary="Readiness and dependency status")
async def readyz(request: Request, response: Response) -> dict:
    """503 only when a required dependency is down; optional ones have fallbacks."""
    required: dict[str, Check] = request.app.state.required_checks
    optional: dict[str, Check] = request.app.state.optional_checks

    async def probe(check: Check) -> bool:
        try:
            async with asyncio.timeout(3):
                await check()
            return True
        except Exception:
            return False

    names = [*required, *optional]
    results = await asyncio.gather(*(probe(c) for c in [*required.values(), *optional.values()]))
    up = dict(zip(names, results, strict=True))
    if not all(up[n] for n in required):
        status = "unavailable"
        response.status_code = 503
    else:
        status = "ok" if all(results) else "degraded"
    return {
        "status": status,
        "dependencies": {n: "ok" if ok else "unavailable" for n, ok in up.items()},
    }
