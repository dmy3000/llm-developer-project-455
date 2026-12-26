"""Изолированная приёмка OpenRouter. Общий журнал для API и потокового bench."""
import argparse
import asyncio
import json
import logging
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from decimal import Decimal, ROUND_CEILING
from pathlib import Path

from core import config, db
from inference import anonymizer, providers, router
from scripts.teacher_budget import LIMIT, MODEL, PROVIDER, URL, WINDOW, validate_route

httpx = providers.httpx
OUTPUT = 4096
RESERVE = WINDOW * 260 + OUTPUT * 380  # нанодоллары, тариф ограничен и на стороне провайдера


def check(ok, message):
    if not ok:
        raise ValueError(message)


class Ledger:
    """Резерв до отправки. Любой запрос без квитанции останавливает всю серию."""

    def __init__(self, path):
        check(path.is_absolute(), "Нужен общий абсолютный путь к журналу")
        self.path = path

    def init(self):
        self.path.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("CREATE TABLE calls (id INTEGER PRIMARY KEY, phase TEXT NOT NULL, "
                         "cost INTEGER NOT NULL, receipt TEXT UNIQUE, inp INTEGER, outp INTEGER, "
                         "trace TEXT, masked INTEGER, card INTEGER)")

    def connect(self):
        return sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True)

    def summary(self):
        with closing(self.connect()) as conn:
            paid, charged, missing = conn.execute(
                "SELECT coalesce(sum(CASE WHEN receipt IS NOT NULL THEN cost END),0), "
                "coalesce(sum(CASE WHEN phase='charged' THEN cost END),0), "
                "count(CASE WHEN receipt IS NULL AND phase!='charged' THEN 1 END) FROM calls").fetchone()
        return dict(paid=paid, outstanding=missing * RESERVE,
                    available=not missing and paid + charged + RESERVE <= LIMIT,
                    **({"charged": charged} if charged else {}))

    def charge_missing_api(self, number, trace):
        """По явному решению учесть весь резерв. Квитанцию и токены не выдумываем."""
        with closing(self.connect()) as conn, conn:
            count = conn.execute("UPDATE calls SET phase='charged' WHERE id=? AND trace=? "
                                 "AND phase='api' AND receipt IS NULL AND cost=?",
                                 (number, trace, RESERVE)).rowcount
            check(count == 1, "Отсутствует указанный незакрытый резерв API")

    def reserve(self, phase, trace, messages):
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            check(phase in ("api", "bench"), "Неизвестный тип запроса")
            paid, missing = conn.execute("SELECT coalesce(sum(cost),0), "
                "count(CASE WHEN receipt IS NULL AND phase!='charged' THEN 1 END) FROM calls").fetchone()
            check(not missing and paid + RESERVE <= LIMIT, "Не закрыт резерв или исчерпан лимит $0,10")
            return conn.execute("INSERT INTO calls (phase, cost, trace, masked, card) VALUES (?,?,?,?,?)",
                                (phase, RESERVE, trace, "[EMAIL]" in messages, "4417" in messages)).lastrowid

    def settle(self, number, body):
        usage = body["usage"]
        inp, out, cost = (usage[k] for k in ("prompt_tokens", "completion_tokens", "cost"))
        receipt = body["id"]
        check(body["model"] == MODEL and body["provider"].lower() == "deepinfra"
              and isinstance(receipt, str) and receipt.strip()
              and type(inp) is int and 0 < inp <= WINDOW and type(out) is int and 0 < out <= OUTPUT
              and type(cost) in (float, int, Decimal) and 0 < cost <= RESERVE / 1e9,
              "Недостоверная квитанция OpenRouter")
        paid = int((Decimal(str(cost)) * 10**9).to_integral_value(rounding=ROUND_CEILING))
        with closing(self.connect()) as conn, conn:
            count = conn.execute("UPDATE calls SET cost=?, receipt=?, inp=?, outp=? "
                                 "WHERE id=? AND receipt IS NULL AND phase!='charged'",
                                 (paid, receipt, inp, out, number)).rowcount
            check(count == 1, "Повтор или потеря квитанции")


class ReceiptStream(httpx.AsyncByteStream):
    """Проверяем финальный usage, сохраняя время доставки первого фрагмента."""

    def __init__(self, response, ledger, number):
        self.response, self.ledger, self.number = response, ledger, number
        self._iterator = self._lines()

    def __aiter__(self):
        # После [DONE] SDK дочитывает тот же поток. Не разбираем квитанцию повторно.
        return self._iterator

    async def _lines(self):
        bill = None
        identity = {}
        async for line in self.response.aiter_lines():
            if line.startswith("data:"):
                data = line[5:].strip()
                if data == "[DONE]":
                    check(bill is not None, "Поток без usage")
                    self.ledger.settle(self.number, {**identity, "usage": bill})
                    yield b"data: [DONE]\n\n"
                    return
                item = json.loads(data, parse_float=Decimal)
                check("error" not in item, "Ошибка в потоке")
                for field in ("id", "model", "provider"):
                    if field in item:
                        check(identity.setdefault(field, item[field]) == item[field], "Смена модели или запроса")
                if item.get("usage") is not None:
                    check(bill is None, "Повтор usage")
                    bill = item["usage"]
            yield (line + "\n").encode()
        raise ValueError("Обрыв до [DONE]")

    async def aclose(self):
        await self.response.aclose()


class PaidTransport(httpx.AsyncHTTPTransport):
    def __init__(self, ledger, phase):
        super().__init__(trust_env=False, retries=0)
        self.ledger, self.phase = ledger, phase

    async def handle_async_request(self, request):
        body = json.loads(request.content)
        streaming = self.phase == "bench"
        check(str(request.url) == URL + "/chat/completions" and request.method == "POST"
              and body["model"] == MODEL and body.get("stream", False) is streaming
              and body.get("n", 1) == 1 and not body.get("plugins")
              and len(request.content) < 100000 and anonymizer._outbound.get() is not None,
              "Запрос вне профиля приёмки")
        anonymizer.check_request(request.content)
        body.update(provider=PROVIDER, reasoning={"enabled": False}, max_tokens=512 if streaming else OUTPUT)
        outbound = httpx.Request("POST", request.url, json=body, extensions=request.extensions,
                                 headers={"Authorization": request.headers["authorization"], "Accept-Encoding": "identity"})
        number = self.ledger.reserve(self.phase, anonymizer.trace.get(), str(body["messages"]))
        response = await super().handle_async_request(outbound)
        if not response.is_success:
            logging.warning("OpenRouter request=%d HTTP=%d", number, response.status_code)
            await response.aclose()
            raise ValueError(f"HTTP {response.status_code}, резерв не снят")
        if streaming:
            return httpx.Response(200, stream=ReceiptStream(response, self.ledger, number),
                                  headers={"Content-Type": "text/event-stream"})
        raw = await response.aread()
        try:
            self.ledger.settle(number, json.loads(raw, parse_float=Decimal))
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            logging.warning("OpenRouter request=%d invalid_receipt=%s", number, type(exc).__name__)
            raise
        return response


async def benchmark(ledger, output):
    from bench import bench
    from openai import AsyncOpenAI

    check(not output.exists(), "Используйте новый файл замера")
    system, prompts = bench.load_suite()
    local_url, key, local_model, _ = bench._provider_config(False)
    check(local_url.rstrip("/") == "http://127.0.0.1:1234/v1" and local_model, "Проверьте локальный сервер")
    clients = {
        "local": AsyncOpenAI(base_url=local_url, api_key=key or "none", max_retries=0,
                             http_client=httpx.AsyncClient(trust_env=False)),
        "cloud": anonymizer.MaskedAsyncOpenAI(AsyncOpenAI(
            base_url=URL, api_key=os.environ["LLM_CLOUD_API_KEY"], max_retries=0,
            http_client=httpx.AsyncClient(transport=PaidTransport(ledger, "bench"), trust_env=False))),
    }
    models = {"local": local_model, "cloud": MODEL}
    records = []

    async def measure(name, prompt):
        m = await bench.measure_request(clients[name], models[name], bench.build_messages(system, prompt))
        check(m["tok_s"] and m["ttft_s"] and m["usage_confirmed"], "Неполное измерение bench")
        return m

    try:
        # Каждый канал прогревается один раз. В измерениях тот же порядок, что у bench.run_client.
        for name in clients:
            await measure(name, prompts[0])
        for i in range(1, len(prompts) + 1):
            prompt = prompts[i % len(prompts)]
            target = router.TARGET[router.classify(prompt)]
            records.append(dict(client=1, turn=i, prompt=prompt, provider=target, model=models[target],
                                **await measure(target, prompt)))
    finally:
        for client in clients.values():
            await client.close()
    timings = [r["ttft_s"] for r in records]
    data = dict(date=datetime.now().isoformat(), provider="hybrid", routing_mode="rule", models=models,
                turns=len(records), clients=1, records=records, ttft_p50_s=bench.percentile(timings, 50),
                ttft_p95_s=bench.percentile(timings, 95), tok_s_avg=sum(r["tok_s"] for r in records)/len(records))
    with output.open("x", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


DOWN = "http://127.0.0.1:1/v1"
LOCAL = "http://127.0.0.1:1234/v1"


def outage_config():
    # Закрытый порт допустим лишь в отдельном процессе без платного ключа.
    check(os.environ.get("LLM_CLOUD_API_KEY") == "disabled"
          and os.environ.get("LLM_CLOUD_BASE_URL") == DOWN
          and os.environ.get("LLM_LOCAL_BASE_URL") in (LOCAL, DOWN)
          and os.environ.get("LLM_CLOUD_MODEL") == MODEL
          and os.environ.get("LLM_PROVIDER_ORDER") == "local,cloud"
          and os.environ.get("ANONYMIZE_CLOUD") == "1"
          and router.mode() == "rule", "Нужен изолированный профиль отказа")


class NoGeneration(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request):
        raise ValueError("Облачная генерация запрещена при автономной проверке версии")


def serve(ledger, browser=False, *, verify_local=False):
    import uvicorn
    from app.main import app
    from starlette.responses import Response

    native = providers._client

    def client(url, model, key):
        if verify_local:
            if url.rstrip("/") == URL and model == MODEL and key == "disabled":
                return native(url, model, "disabled", transport=NoGeneration())
            check(url.rstrip("/") == LOCAL and model == os.environ["LLM_LOCAL_MODEL"],
                  "Ожидалась локальная модель выпуска")
            return native(url, model, "disabled")
        if ledger is None:
            outage_config()
            check((url == DOWN and model == MODEL and key == "disabled") or
                  (url == os.environ["LLM_LOCAL_BASE_URL"] and model == os.environ["LLM_LOCAL_MODEL"]),
                  "Чужой адрес в профиле отказа")
            return native(url, model, "disabled")
        if url.rstrip("/") == URL and model == MODEL:
            return native(url, model, key, transport=PaidTransport(ledger, "api"))
        check(url.rstrip("/") in (LOCAL, "http://127.0.0.1:8659/v1", DOWN)
              and model == os.environ["LLM_LOCAL_MODEL"], "Провайдер вне стенда")
        return native(url, model, "disabled")

    async def restricted(scope, receive, send):
        if scope["type"] == "http":
            owner = dict(scope["headers"]).get(b"x-eval-owner", b"").decode()
            if not owner or not db.eval_owner_present(owner):
                return await Response(status_code=403)(scope, receive, send)
        return await app(scope, receive, send)

    providers._client = client
    try:
        if browser:
            from scripts.acceptance_browser import run
            run(app, restricted, offline=ledger is None, down=os.environ["LLM_LOCAL_BASE_URL"] == DOWN)
        else:
            uvicorn.run(restricted, host="127.0.0.1", port=config.BACKEND_PORT, access_log=False, log_level="warning")
    finally:
        providers._client = native


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["init", "status", "api", "bench", "outage", "verify-local"])
    parser.add_argument("--ledger", type=Path)
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.browser and args.mode not in ("api", "outage"):
        parser.error("--browser требует api или outage")
    if args.mode == "verify-local":
        db.demo_target()
        check(args.ledger is None and config.ROOT == Path.cwd()
              and os.getenv("LLM_CLOUD_API_KEY") == "disabled"
              and os.getenv("LLM_CLOUD_BASE_URL") == URL and os.getenv("LLM_CLOUD_MODEL") == MODEL
              and os.getenv("ANONYMIZE_CLOUD") == "1"
              and os.getenv("LLM_PROVIDER_ORDER") == "local,cloud"
              and router.mode() == "rule", "Нужны код тега и профиль выпуска без ключа")
        serve(None, verify_local=True)
        raise SystemExit(0)
    if args.mode == "outage":
        check(args.ledger is None, "В режиме отказа платный журнал недоступен")
        db.demo_target()
        outage_config()
        serve(None, args.browser)
        raise SystemExit(0)
    if not args.ledger:
        parser.error("Нужен общий --ledger")
    ledger = Ledger(args.ledger)
    if args.mode == "init":
        ledger.init()
    elif args.mode == "status":
        totals = ledger.summary()
        print(f"Оплачено ${totals['paid']/1e9:.9f}, резерв ${totals['outstanding']/1e9:.9f}")
        if "charged" in totals:
            print(f"Учтено без квитанции ${totals['charged']/1e9:.9f}")
        check(totals["available"], "Нет допуска к следующему запросу")
    else:
        db.demo_target()
        check(os.environ.get("ANONYMIZE_CLOUD") == "1" and not os.getenv("LLM_CAPTURE_DIR")
              and os.getenv("LLM_CLOUD_MODEL") == MODEL and os.getenv("LLM_CLOUD_BASE_URL", "").rstrip("/") == URL
              and os.getenv("LLM_CLOUD_API_KEY"), "Проверьте маскирование и настройки провайдера")
        check(ledger.summary()["available"], "Проверьте бюджет и квитанции до запуска")
        response = httpx.get(URL + "/models/" + MODEL + "/endpoints", trust_env=False, timeout=15)
        validate_route(response.raise_for_status().json()["data"]["endpoints"])
        if args.mode == "api":
            serve(ledger, args.browser)
        else:
            check(args.output and router.mode() == "rule", "Нужны --output и режим rule")
            asyncio.run(benchmark(ledger, args.output))
