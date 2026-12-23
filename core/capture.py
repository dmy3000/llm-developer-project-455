"""Захват ровно одного запроса модели на время учёта генерации."""
import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

_current = ContextVar("generation", default=None)


@contextmanager
def generation(request, answer):
    token = _current.set((request, answer))
    try:
        yield
    finally:
        _current.reset(token)


def active():
    return bool(os.getenv("LLM_CAPTURE_DIR")) and _current.get() is not None


def save(row_id, values):
    """Пишем только сообщения и имена инструментов. Заголовки HTTP не сохраняем."""
    try:
        request, answer = _current.get()
        if isinstance(request, bytes):
            request = json.loads(request)
        trace, agent, model, provider, version, inp, out, elapsed = values
        if isinstance(answer, dict):
            answer = {k: answer[k] for k in ("role", "content", "tool_calls", "refusal") if k in answer}
        data = dict(call_id=row_id, trace_id=trace, agent=agent, provider=provider,
                    model=model, model_version=version, input_tokens=inp, output_tokens=out,
                    latency_ms=elapsed, thread=request["messages"], response=answer,
                    tools=[tool["function"]["name"] for tool in request.get("tools") or []])
        folder = Path(os.environ["LLM_CAPTURE_DIR"])
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = folder / f".{row_id}-{uuid4().hex}.tmp"
        with open(tmp, "x", encoding="utf-8", opener=lambda path, flags: os.open(path, flags, 0o600)) as f:
            json.dump(data, f, ensure_ascii=False, allow_nan=False)
        tmp.replace(folder / (tmp.stem.lstrip(".") + ".json"))
    except Exception as exc:
        # Агент не повторяет действие. Сборщик отклонит ход при сверке с БД.
        logging.getLogger(__name__).error("capture id=%s error=%s", row_id, type(exc).__name__)
