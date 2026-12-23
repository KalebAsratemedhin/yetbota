from __future__ import annotations

import hmac
import logging
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.domain.ports import DependencyUnavailable
from app.services.chat import ChatService
from app.services.chat_quota import LoginRequired, RateLimited, Reservation

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Chat"])


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=8000)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    history: list[ChatTurn] = Field(default_factory=list, max_length=20)


class ChatSource(BaseModel):
    kind: str
    entity_id: str
    score: float
    title: str = ""
    text: str = ""
    parent_id: str | None = None
    post_id: str | None = None


class ChatResponse(BaseModel):
    reply: str
    model: str
    sources: list[ChatSource]
    # Free messages left for a public visitor; null when signed in.
    free_messages_left: int | None = None


def get_chat_service(request: Request) -> ChatService:
    svc = getattr(request.app.state, "chat", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="chat service unavailable")
    return svc


def _error(
    status: int, code: str, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    """Same error shape as the Go services."""
    return JSONResponse(
        {"error": {"code": code, "message": message}}, status_code=status, headers=headers
    )


async def _reserve(request: Request) -> tuple[Reservation, bool]:
    """Count this message against the caller's limit. Returns (reservation, is_public)."""
    state = request.app.state
    header = request.headers.get("authorization", "").strip()
    if header:
        # A bad token is an error, not a public visitor: the client should refresh it.
        scheme, _, token = header.partition(" ")
        user_id = None
        if scheme.lower() == "bearer" and token.strip():
            user_id = await state.identity.user_id(token.strip())
        if user_id is None:
            raise PermissionError
        return await state.chat_quota.take_for_user(user_id), False

    # Visitor id and IP are only believable when our own website vouches for them.
    expected = state.service_token
    given = request.headers.get("x-service-token", "")
    if not expected or not hmac.compare_digest(given.encode(), expected.encode()):
        raise PermissionError
    try:
        visitor_id = UUID(request.headers.get("x-visitor-id", ""))
    except ValueError:
        raise PermissionError from None
    ip = request.headers.get("x-client-ip", "")
    return await state.chat_quota.take_for_visitor(visitor_id, ip), True


@router.post("/chat", response_model=ChatResponse, summary="RAG chat over posts, comments, and Q&A")
async def chat(
    body: ChatRequest,
    request: Request,
    svc: Annotated[ChatService, Depends(get_chat_service)],
) -> ChatResponse | JSONResponse:
    try:
        reservation, is_public = await _reserve(request)
    except PermissionError:
        return _error(401, "UNAUTHORIZED", "unauthorized")
    except LoginRequired:
        return _error(403, "LOGIN_REQUIRED", "sign in to keep chatting")
    except RateLimited as e:
        return _error(
            429, "RATE_LIMITED", "too many messages", {"Retry-After": str(e.retry_after_s)}
        )
    except DependencyUnavailable as e:
        logger.warning("chat_auth_unavailable reason=%s", e)
        return _error(503, "UNAVAILABLE", "cannot verify sign-in right now")

    try:
        result = await _answer(svc, body)
    except BaseException:
        # No reply (error or disconnect), so it should not cost a message.
        try:
            await request.app.state.chat_quota.give_back(reservation)
        except Exception:
            logger.exception("chat_quota_give_back_failed")
        raise
    return ChatResponse(
        reply=result["reply"],
        model=result["model"],
        sources=[ChatSource(**s) for s in result["sources"]],
        free_messages_left=reservation.remaining if is_public else None,
    )


async def _answer(svc: ChatService, body: ChatRequest) -> dict:
    history = [{"role": t.role, "content": t.content} for t in body.history]
    try:
        return await svc.chat(body.message, history=history)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        msg = str(e)
        if "not configured" in msg or "API_KEY" in msg:
            raise HTTPException(status_code=503, detail=msg) from e
        raise HTTPException(status_code=502, detail=msg) from e
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"chat failed: {e}") from e
