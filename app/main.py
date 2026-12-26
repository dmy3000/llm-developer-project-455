"""Backend + оркестратор: HTTP-граница чата.

    uvicorn app.main:app --host 127.0.0.1 --port 8000

  POST /api/session                      {"user": "anna"} → открыть сессию
  POST /api/chat                         {"session_id", "message", "pending_id"?} → SSE-поток хода
  POST /api/cards/{pending_id}/decision  подтверждение карточки (с контрактов)

События SSE хода: plan / card / reply / error / done.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

from app import orchestrator, permissions, sessions
from core import config
from inference.providers import PoolUnavailable

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    from inference import setup_pool

    providers = setup_pool()  # пул провайдеров из .env (порядок LLM_PROVIDER_ORDER)
    from evals.profile import profile
    app.state.profile = profile()
    config.MODEL_NAME = providers[0].model  # модель по умолчанию для сборки агентов
    try:
        yield
    finally:
        for provider in providers:
            await provider.client.close()


app = FastAPI(title="bank-chat-ai", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # demo: чат-фронтенд живёт на отдельном порту стенда
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
async def health(request: Request) -> dict:
    if owner := request.headers.get("x-eval-owner"):
        from core import db
        idle = not any(s.turn_lock.locked() for s in sessions.SESSIONS.values())
        if idle and db.eval_owner_present(owner):
            return {"eval_ready": True, "profile": app.state.profile}
        return {"eval_ready": False}
    return {"status": "ok", "service": "backend"}


@app.post("/api/session")
async def create_session(body: dict) -> dict:
    login = body.get("user", "")
    user = config.USERS.get(login)
    if user is None:
        raise HTTPException(status_code=400, detail=f"неизвестный пользователь: {login}")
    session = await sessions.open_session(login)
    visible = permissions.visible_tools(session.allowlist, session.pool.tool_names())
    return {
        "session_id": session.session_id,
        "name": user.name,
        "role": user.role,
        "visible_tools": sorted(visible),
    }


@app.post("/api/cards/{pending_id}/decision")
async def decide_card(pending_id: str, body: dict) -> dict:
    """Кнопка карточки: «да» исполняет, «нет» отменяет (детерминированный код)."""
    session = sessions.get(body.get("session_id", ""))
    if session is None:
        raise HTTPException(status_code=404, detail="сессия не найдена")
    answer = body.get("answer")
    if answer not in ("yes", "no"):
        raise HTTPException(status_code=400, detail="answer: yes|no")
    async with session.turn():
        return await orchestrator.decide(session, pending_id, answer, input_ok=True)


def _eval_request(request: Request) -> bool:
    from core import db

    owner = getattr(request, "headers", {}).get("x-eval-owner")
    if not owner:
        return False
    try:
        db.demo_target()
    except db.StandBusy:
        return False
    return db.eval_owner_present(owner)


@app.post("/api/chat")
async def chat(request: Request) -> StreamingResponse:
    body = await request.json()
    session = sessions.get(body.get("session_id", ""))
    if session is None:
        raise HTTPException(status_code=404, detail="сессия не найдена — откройте новую")
    pending_id = body.get("pending_id")
    if "pending_id" in body and (not isinstance(pending_id, str) or not pending_id.strip()):
        raise HTTPException(status_code=400, detail="ожидается непустой pending_id")
    message_id = body.get("message_id")
    if "message_id" in body and (not isinstance(message_id, str)
                                 or not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", message_id)):
        raise HTTPException(status_code=400, detail="Некорректный message_id")
    message = str(body.get("message", "")).strip()
    if not message:
        raise HTTPException(status_code=400, detail="пустое сообщение")

    queue: asyncio.Queue = asyncio.Queue()

    async def run() -> None:
        try:
            async with session.turn() as trace_id:
                if message_id:
                    from app.escalation import delivery_for
                    session.delivery = delivery_for(session, message_id, message, pending_id)
                evaluating = _eval_request(request)
                if evaluating:
                    session.kb_searches = []

                async def emit(event: dict) -> None:
                    if event.get("type") == "reply" and getattr(session, "kb_searches", None):
                        event = dict(event, kb_searches=list(session.kb_searches))
                    await queue.put({**event, "trace_id": trace_id})

                try:
                    if pending_id is None:
                        await orchestrator.run_turn(session, message, emit)
                    else:
                        await orchestrator.run_turn(session, message, emit, pending_id=pending_id)
                except PoolUnavailable:
                    await emit({"type": "error", "detail": "Все модели временно недоступны."})
                except Exception as exc:
                    log.warning("trace=%s failure=%s", trace_id, type(exc).__name__)
                    await emit({"type": "error", "detail": "Не удалось завершить запрос. Проверьте состояние операции."})
                # Сохраняем реальный маршрут также при ошибке генерации. Сам error остаётся в SSE.
                if evaluating:
                    from inference.providers import route_evidence
                    decision = route_evidence(trace_id)
                    if decision:
                        await emit({"type": "routing", "decision": decision})
        finally:
            await queue.put(None)

    task = asyncio.create_task(run())

    async def stream():
        try:
            while True:
                event = await queue.get()
                if event is None:
                    break
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            yield "data: {\"type\": \"done\"}\n\n"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    return StreamingResponse(stream(), media_type="text/event-stream")
