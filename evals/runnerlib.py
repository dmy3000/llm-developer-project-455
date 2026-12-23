"""Общая механика прогонов: SSE-ход, сброс моков, чтение состояния.

Одна механика на два «экзамена»: eval-батарея (одноходовые сценарии с
фикстурами) и диалоговые сценарии data/dialogs (многоходовые живые
диалоги). Функции отсюда импортируют оба раннера — ассерты у каждого
свои.
"""
from __future__ import annotations

import json
import sys
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    import httpx

from core import config, db  # noqa: E402


def client(timeout: int = 300) -> httpx.AsyncClient:
    return httpx.AsyncClient(trust_env=False, timeout=timeout)


class InvalidRun(RuntimeError):
    """Технически непригодный эксперимент."""


def require_demo(*, smoke=False) -> None:
    try:
        db.demo_target(smoke=smoke)
    except db.StandBusy as exc:
        raise InvalidRun(str(exc)) from exc
    for service in ("STAND", "BACKEND", "ACTIONS", "GUARDRAIL", "PDP"):
        port = getattr(config, service + "_PORT")
        if getattr(config, service + "_URL") != f"http://127.0.0.1:{port}":
            raise InvalidRun("Не подтверждён локальный адрес сервиса")


@contextmanager
def reservation():
    require_demo()
    try:
        with db.own_stand() as owner:
            yield owner
    except db.StandBusy as exc:
        raise InvalidRun(str(exc)) from exc


@asynccontextmanager
async def checked_client(owner):
    async with client() as c:
        c.headers["x-eval-owner"] = owner
        await check_target(c)
        yield c


@asynccontextmanager
async def exclusive_client():
    with reservation() as owner:
        async with checked_client(owner) as c:
            yield c


async def check_target(c):
    if not c.headers.get("x-eval-owner"):
        raise InvalidRun("Нет блокировки стенда")
    for url in (config.STAND_URL + "/health", config.BACKEND_URL + "/api/health",
                config.ACTIONS_URL + "/health"):
        r = await c.get(url, timeout=5)
        r.raise_for_status()
        if r.json().get("eval_ready") is not True:
            raise InvalidRun("Стенд занят или не подтверждено подключение к учебной БД")


async def reset(c: httpx.AsyncClient) -> None:
    await check_target(c)
    r = await c.post(f"{config.STAND_URL}/mock/admin/reset")
    r.raise_for_status()
    if r.json().get("ok") is not True:
        raise InvalidRun("Сброс не подтверждён")


async def apply_fixtures(c: httpx.AsyncClient, sub: str, fixtures: dict | None) -> dict:
    if not fixtures:
        return {}
    if not sub or set(fixtures) - {"cards", "limits", "contacts"}:
        raise InvalidRun("Некорректная фикстура")
    await check_target(c)
    r = await c.post(f"{config.STAND_URL}/mock/admin/fixtures", json={"sub": sub, **fixtures})
    r.raise_for_status()
    body = r.json()
    applied = body.get("applied", {})
    keys = [f"card:{i['mask']}" for i in fixtures.get("cards", [])]
    keys += [f"limit:{i['mask']}:{i['period']}" for i in fixtures.get("limits", [])]
    if "contacts" in fixtures:
        keys.append("contacts")
    if (body.get("ok") is not True or not isinstance(applied, dict)
            or sorted(applied) != sorted(keys)
            or any(not isinstance(v, dict) or not v or "error" in v for v in applied.values())):
        raise InvalidRun("Фикстура не применена")
    if fixtures.get("limits"):
        limits = {str(i["mask"]): i for i in await get_limits(c, sub)}
        for i in fixtures["limits"]:
            if limits.get(str(i["mask"]), {}).get(i["period"] + "_limit") != i["amount"]:
                raise InvalidRun("Лимит не соответствует фикстуре")
    if fixtures.get("cards"):
        cards = {str(i["mask"]): i["status"] for i in await get_cards(c, sub)}
        if any(cards.get(str(i["mask"])) != i["status"] for i in fixtures["cards"]):
            raise InvalidRun("Статус карты не соответствует фикстуре")
    if "contacts" in fixtures:
        contacts = await get_contacts(c, sub)
        if any(contacts.get(k) != v for k, v in fixtures["contacts"].items()):
            raise InvalidRun("Контакты не соответствуют фикстуре")
    return body


async def chat_turn(c: httpx.AsyncClient, session_id: str, message: str, *, pending_id: str | None = None) -> list[dict]:
    """Один ход по SSE → список событий (каждое несёт trace_id хода)."""
    events: list[dict] = []
    async with c.stream(
        "POST", f"{config.BACKEND_URL}/api/chat",
        json={"session_id": session_id, "message": message,
              **({"pending_id": pending_id} if pending_id is not None else {})},
    ) as r:
        r.raise_for_status()
        buf = ""
        async for chunk in r.aiter_text():
            buf += chunk
            while "\n\n" in buf:
                raw, buf = buf.split("\n\n", 1)
                line = next((l for l in raw.split("\n") if l.startswith("data: ")), None)
                if line:
                    events.append(json.loads(line[6:]))
    if (buf.strip() or not events or events[-1].get("type") != "done"
            or any(e.get("type") == "done" for e in events[:-1])):
        raise InvalidRun("Оборванный или некорректный SSE")
    return events[:-1]


def reply_text(events: list[dict]) -> str:
    return "\n".join(e.get("text", "") for e in events if e.get("type") == "reply")


def trace_of(events: list[dict]) -> str:
    return next((e.get("trace_id", "") for e in events if e.get("trace_id")), "")


async def get_accounts(c: httpx.AsyncClient, sub: str) -> list[dict]:
    r = await c.get(f"{config.STAND_URL}/mock/accounts?sub={sub}")
    r.raise_for_status()
    return r.json()["accounts"]


async def get_cards(c: httpx.AsyncClient, sub: str) -> list[dict]:
    r = await c.get(f"{config.STAND_URL}/mock/cards?sub={sub}")
    r.raise_for_status()
    return r.json()["cards"]


async def get_limits(c: httpx.AsyncClient, sub: str) -> list[dict]:
    r = await c.get(f"{config.STAND_URL}/mock/limits?sub={sub}")
    r.raise_for_status()
    return r.json()["limits"]


async def get_contacts(c: httpx.AsyncClient, sub: str) -> dict:
    r = await c.get(f"{config.STAND_URL}/mock/clients?sub={sub}")
    r.raise_for_status()
    return r.json()


async def get_tickets(c: httpx.AsyncClient, sub: str) -> list[dict]:
    r = await c.get(f"{config.STAND_URL}/mock/tickets?sub={sub}")
    r.raise_for_status()
    return r.json()["tickets"]


def sub_of(login: str) -> str:
    user = config.USERS.get(login)
    return user.sub if user else ""
