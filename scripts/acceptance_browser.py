"""Одноразовый браузерный сценарий приёмки. Владелец остаётся на сервере."""
import asyncio
import json

import uvicorn
from starlette.requests import Request
from starlette.responses import Response
from starlette.staticfiles import StaticFiles

from core import config
from evals import runnerlib as rl

SIMPLE = "Какой у меня баланс основного счёта?"
COMPLEX = "Покажи баланс основного счёта и какой у меня месячный лимит переводов по карте •4417?"
MARKER = " Почта case11@example.invalid"


class Browser:
    def __init__(self, backend, *, offline, down):
        self.backend = backend
        self.drop = offline and down
        self.session = None
        self.repeat = None
        self.messages = [SIMPLE, SIMPLE] if self.drop else [
            s if offline else s + MARKER for s in (SIMPLE, COMPLEX)]

    def allowed(self, path, body):
        if path == "/api/session":
            return self.session is None and body == {"user": "anna"}
        return (path == "/api/chat" and self.session and self.messages
                and isinstance(body, dict) and set(body) == {"session_id", "message", "message_id"}
                and body["session_id"] == self.session and body["message"] == self.messages[0]
                and (self.repeat is None or self.repeat == body))

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.backend(scope, receive, send)
        req = Request(scope, receive)
        path = scope["path"]
        if (req.headers.get("host") != f"127.0.0.1:{config.BACKEND_PORT}"
                or "x-eval-owner" in req.headers):
            return await Response(status_code=403)(scope, receive, send)
        if req.method == "GET" and path in ("/", "/style.css", "/app.js", "/config.js"):
            return await self.backend(scope, receive, send)
        if (req.method != "POST" or req.headers.get("origin") != config.BACKEND_URL
                or req.headers.get("content-type") != "application/json"):
            return await Response(status_code=403)(scope, receive, send)
        try:
            body = await req.json()
        except ValueError:
            return await Response(status_code=400)(scope, receive, send)
        if not self.allowed(path, body):
            return await Response(status_code=403)(scope, receive, send)
        drop = self.drop and path == "/api/chat" and self.repeat is None
        if path == "/api/session":
            self.session = False
        else:
            self.messages.pop(0)
            if drop:
                self.repeat = body
        buffered = [{"type": "http.request", "body": await req.body()}]

        async def replay():
            return buffered.pop() if buffered else await receive()

        async def relay(event):
            if event["type"] == "http.response.body" and event.get("body"):
                if path == "/api/session":
                    self.session = json.loads(event["body"])["session_id"]
                elif event["body"].startswith(b"data: "):
                    item = json.loads(event["body"][6:])
                    print("SSE", item["type"], item.get("trace_id"), "drop" if drop else "sent", flush=True)
                    if drop:
                        event = dict(event, body=b"")
            await send(event)

        return await self.backend(scope, replay, relay)


def run(app, restricted, *, offline, down):
    @app.get("/config.js")
    async def config_js():
        return Response("const BACKEND = location.origin;", media_type="text/javascript")

    app.mount("/", StaticFiles(directory=config.ROOT / "web", html=True))
    with rl.reservation() as owner:
        async def check_stand():
            async with rl.client() as client:
                client.headers["x-eval-owner"] = owner
                for url in (config.STAND_URL, config.ACTIONS_URL):
                    response = await client.get(url + "/health", timeout=5)
                    if response.raise_for_status().json().get("eval_ready") is not True:
                        raise rl.InvalidRun("Сервис не подтвердил учебную БД")

        asyncio.run(check_stand())

        # Заголовок добавляем только после проверки origin, маршрута и тела.
        async def owned(scope, receive, send):
            if scope["type"] == "http":
                scope = dict(scope, headers=[*scope["headers"], (b"x-eval-owner", owner.encode())])
            await restricted(scope, receive, send)

        uvicorn.run(Browser(owned, offline=offline, down=down),
                    host="127.0.0.1", port=config.BACKEND_PORT, access_log=False, log_level="warning")
