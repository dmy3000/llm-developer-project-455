"""Пул с привязкой провайдера к ходу и переключением внутри одного запроса."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, replace
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from core import capture
from inference import anonymizer, degrade, router

from agents import Model, OpenAIChatCompletionsModel, RunConfig, Runner
from openai import APIConnectionError, APIStatusError, AsyncOpenAI

try:
    import httpx2 as httpx
except ImportError:
    import httpx

ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger(__name__)


class PoolUnavailable(RuntimeError):
    """Все разрешённые для этого запроса модели недоступны."""


class InvalidModelResponse(ValueError):
    """Успешный HTTP-статус с неверным телом или именем модели."""


@dataclass
class Provider:
    name: str
    model: str
    client: Any
    cooldown_until: float = 0.0
    requires_mask: bool = False

    def live(self) -> bool:
        return time.monotonic() >= self.cooldown_until

    def cool_down(self) -> None:
        degrade.invalidate(self)
        self.cooldown_until = time.monotonic() + float(os.getenv("LLM_FAILOVER_COOLDOWN_SEC", "60"))

    def describe(self) -> dict:
        return {"name": self.name, "model": self.model}


PROVIDERS: list[Provider] = []
TRACE_PROVIDERS: dict[str, str] = {}


@dataclass(frozen=True)
class Route:
    mode: str
    track: str
    source: str
    reason: str = ""

    @property
    def target(self):
        return router.TARGET[self.track]


_routes: dict[str, Route] = {}
_pending: dict[str, asyncio.Task] = {}
_failures: dict[str, list[str]] = {}


# Хук видит исходный JSON до того, как SDK заменит пропущенные счётчики нулями.
_wire_usage = ContextVar("wire_usage", default=None)


def _counts(usage):
    def count(key):
        value = usage.get(key) if isinstance(usage, dict) else None
        return value if type(value) is int and 0 <= value <= 2147483647 else None
    return count("prompt_tokens"), count("completion_tokens")


def _sdk_usage(raw, counts):
    """SDK требует целые счётчики. В учёте неизвестные значения остаются NULL."""
    if not isinstance(raw, dict):
        return None
    prompt, completion = counts
    usage = {"prompt_tokens": prompt or 0, "completion_tokens": completion or 0}
    total = raw.get("total_tokens")
    usage["total_tokens"] = total if type(total) is int and total >= 0 else sum(usage.values())
    for key in ("prompt_tokens_details", "completion_tokens_details"):
        details = raw.get(key)
        if isinstance(details, dict):
            usage[key] = {k: v for k, v in details.items() if type(v) is int and v >= 0}
    return usage


class _CompletionClient(httpx.AsyncClient):
    """Проверяем ответ до разбора SDK, даже если провайдер испортил статистику."""

    def __init__(self, model, **kwargs):
        super().__init__(**kwargs)
        self.expected_model = model

    async def send(self, request, **kwargs):
        anonymizer.check_request(request.content, required=getattr(self, "requires_mask", False))
        response = await super().send(request, **kwargs)
        if not response.is_success:
            return response
        await response.aread()
        try:
            payload = response.json()
        except ValueError as exc:
            raise InvalidModelResponse("Ответ модели не является JSON") from exc
        if not isinstance(payload, dict) or payload.get("model") != self.expected_model:
            raise InvalidModelResponse("Модель ответа отличается от настроенной")
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise InvalidModelResponse("Нет ответа модели")
        message = choices[0].get("message")
        if not isinstance(message, dict) or not any(
            message.get(k) for k in ("content", "tool_calls", "refusal", "function_call")
        ):
            raise InvalidModelResponse("Пустой ответ модели")

        raw = payload.get("usage")
        counts = _counts(raw)
        target = _wire_usage.get()
        if target is not None:
            target.append((counts, request.content, message))
        if raw is None:
            return response
        payload["usage"] = _sdk_usage(raw, counts)
        # Тело уже распаковано. Длину и кодировку для нового JSON задаёт HTTP-клиент.
        headers = {k: v for k, v in response.headers.items()
                   if k not in ("content-length", "content-encoding", "transfer-encoding")}
        return httpx.Response(response.status_code, json=payload, headers=headers,
                              request=request, extensions=response.extensions)


def _client(url: str, model: str, key: str, *, transport=None):
    client = _CompletionClient(model, trust_env=False, timeout=180, transport=transport)
    return AsyncOpenAI(base_url=url, api_key=key or "none", max_retries=0,
                       timeout=180, http_client=client)


def setup_pool() -> list[Provider]:
    names = os.getenv("LLM_PROVIDER_ORDER", "cloud,local").split(",")
    configs = {}
    for name in dict.fromkeys(n.strip() for n in names if n.strip()):
        prefix = f"LLM_{name.upper()}_"
        url, model, key = (os.getenv(prefix + k, "").strip() for k in ("BASE_URL", "MODEL", "API_KEY"))
        if not (url or model or key):
            continue
        endpoint = urlparse(url)
        if (not model or endpoint.scheme not in ("http", "https") or not endpoint.hostname
                or (name == "cloud" and not key)):
            raise SystemExit(f"Проверьте конфигурацию {prefix}BASE_URL, MODEL и API_KEY")
        configs[name] = (url, model, key)
    if not configs:
        raise SystemExit("Нет настроенных провайдеров LLM")
    pool = []
    for name, args in configs.items():
        client = _client(*args)
        if name == "cloud":
            transport = getattr(client, "_client", None)
            if isinstance(transport, _CompletionClient):
                transport.requires_mask = True
            if os.getenv("ANONYMIZE_CLOUD", "1") != "0":
                client = anonymizer.MaskedAsyncOpenAI(client)
        pool.append(Provider(name, args[1], client, requires_mask=name == "cloud"))
    degrade.invalidate()
    PROVIDERS[:] = pool
    for trace in set(_routes) | set(_pending) | set(_availability):
        finish_turn(trace)
    TRACE_PROVIDERS.clear()
    return PROVIDERS


def enabled() -> bool:
    return bool(PROVIDERS)


_availability: dict[str, dict[str, str]] = {}


def protected(p):
    return isinstance(p.client, anonymizer.MaskedAsyncOpenAI) and os.getenv("ANONYMIZE_CLOUD", "1") != "0"


async def begin_hybrid(trace_id):
    if not PROVIDERS:
        return
    states = (await asyncio.to_thread(degrade.check, list(PROVIDERS)))["states"]
    for p in PROVIDERS:
        if p.name not in states or (p.name == "cloud" and not protected(p)):
            states[p.name] = "unsafe"
        elif states[p.name] == "up" and not p.live():
            states[p.name] = "down"
    _availability[trace_id] = states
    if "up" not in states.values():
        raise PoolUnavailable("Нет доступного безопасного канала")


def outage(trace_id):
    states = _availability.get(trace_id)
    return bool(states) and set(states) == {p.name for p in PROVIDERS} and set(states.values()) == {"down"}


def turn_mode(trace_id):
    states = _availability.get(trace_id)
    if states and len(states) == 1 and "up" in states.values():
        return "ok"
    return degrade.mode_for(states) if states else "ok"


def failed(trace_id, provider):
    if trace_id in _routes:
        _failures.setdefault(trace_id, []).append(provider.name + ":generation")
    if trace_id in _availability:
        _availability[trace_id][provider.name] = "down"
    provider.cool_down()


def _select(trace_id: str, tried: set[str]) -> Provider:
    sticky = TRACE_PROVIDERS.get(trace_id)
    if trace_id in _pending:
        raise PoolUnavailable("Маршрут ещё не определён")
    route = _routes.get(trace_id)
    if route:
        sticky = sticky or route.target
    # Даже прямой вызов агента без предварительной пробы не обходит защиту гибрида.
    candidates = [p for p in PROVIDERS if p.name not in tried and p.live()
                  and (not p.requires_mask or protected(p))]
    states = _availability.get(trace_id)
    if states is not None:
        for p in PROVIDERS:
            if p.name == "cloud" and not protected(p):
                states[p.name] = "unsafe"
            elif not p.live() and states.get(p.name) == "up":
                states[p.name] = "down"
        candidates = [p for p in candidates if states.get(p.name) == "up"]
    if route:
        if states is None and route.target == "local":
            candidates = [p for p in candidates if p.name == "local" or protected(p)]
        if not any(p.name == sticky for p in candidates) and not tried:
            _failures.setdefault(trace_id, []).append(sticky + ":unavailable")
    if not candidates:
        raise PoolUnavailable("Нет доступных провайдеров")
    chosen = next((p for p in candidates if p.name == sticky), candidates[0])
    if trace_id:
        TRACE_PROVIDERS[trace_id] = chosen.name
    return chosen


def resolve(trace_id: str, agent_id: str = "") -> Provider:
    return _select(trace_id, set())


def finish_turn(trace_id: str) -> None:
    _availability.pop(trace_id, None)
    task = _pending.pop(trace_id, None)
    if task:
        task.cancel()
    _routes.pop(trace_id, None)
    _failures.pop(trace_id, None)
    TRACE_PROVIDERS.pop(trace_id, None)


def route_evidence(trace_id):
    route = _routes.get(trace_id)
    if route:
        return dict(trace_id=trace_id, mode=route.mode, track=route.track, target=route.target,
                    source=route.source, reason=route.reason, failures=list(_failures.get(trace_id, [])))


def route_turn(trace_id: str, message: str, *, blocked=False) -> str:
    if trace_id in _routes:
        return _routes[trace_id].track
    mode = router.mode()
    if mode == "off":
        return ""
    if trace_id in _pending or (mode == "prompt" and not blocked):
        raise RuntimeError("Дождитесь route_turn_async до обращения к пулу")
    route = Route(mode, router.classify(message), "blocked" if blocked else "rule")
    if trace_id:
        _routes[trace_id] = route
    return route.track


async def _prompt_route(trace_id, message):
    from core import usage

    reasons = []

    def record(counts, elapsed, fallback):
        model = router.model_name()
        version = version_of(Provider("local", model, None))
        try:
            usage.record((trace_id, "local:router", model, "local", version, *counts, elapsed))
        except (ValueError, OSError) as exc:
            raise RuntimeError("Не удалось записать вызов маршрутизатора") from exc

    track = await router.classify_with_model(message, on_generation=record if trace_id else None,
                                            on_fallback=reasons.append)
    return Route("prompt", track, "fallback" if reasons else "model", reasons[0] if reasons else "")


async def route_turn_async(trace_id: str, message: str, *, blocked=False) -> str:
    if trace_id in _routes:
        return _routes[trace_id].track
    task = _pending.get(trace_id)
    if task is None:
        if blocked or router.mode() != "prompt":
            return route_turn(trace_id, message, blocked=blocked)
        if not trace_id:
            return (await _prompt_route("", message)).track
        task = asyncio.create_task(_prompt_route(trace_id, message))
        _pending[trace_id] = task
    # Отмена отдельного потребителя не отменяет задачу соседнего агента.
    route = await asyncio.shield(task)
    if _pending.get(trace_id) is task:
        _routes[trace_id] = route
        del _pending[trace_id]
    if _routes.get(trace_id) is not route:
        raise asyncio.CancelledError
    return route.track


def version_of(provider: Provider) -> str:
    """Версия модельного слоя для провайдера (выпуск: из versions.json)."""
    try:
        data = json.loads((ROOT / "versions.json").read_text(encoding="utf-8"))
        release = data.get("releases", {}).get(data.get("current", ""), {})
        models = release.get("inference", {}).get("routing_models", [])
        if {"name": provider.name, "model": provider.model} in [release.get("provider"), *models]:
            return data.get("current", "")
    except (OSError, ValueError, AttributeError, TypeError):
        log.warning("Не удалось прочитать реестр версий")
    return ""


class TurnModel(Model):
    """Runner сохраняет историю и результаты инструментов между запросами модели."""

    def __init__(self, trace_id: str, on_generation=None):
        self.on_generation = on_generation
        self.trace_id = trace_id
        self.provider = resolve(trace_id)

    async def get_response(self, *args, **kwargs):
        tried = set()
        request_id = uuid.uuid4().hex[:12]
        while True:
            provider = _select(self.trace_id, tried)
            tried.add(provider.name)
            adapter = OpenAIChatCompletionsModel(model=provider.model, openai_client=provider.client)
            info = (self.trace_id, request_id, len(tried), provider.name)
            usage = []
            token = _wire_usage.set(usage)
            marker = anonymizer.trace.set(self.trace_id)
            start = time.monotonic()
            try:
                result = await adapter.get_response(*args, **kwargs)
            except APIStatusError as exc:
                log.warning("trace=%s request=%s attempt=%s provider=%s status=%s", *info, exc.status_code)
                if exc.status_code != 429 and not 500 <= exc.status_code < 600:
                    raise
            except APIConnectionError as exc:
                # Клиент оборачивает и ошибки проверки ответа в APIConnectionError.
                if exc.__cause__ and not isinstance(exc.__cause__, (httpx.TransportError, OSError)):
                    raise exc.__cause__ from None
                log.warning("trace=%s request=%s attempt=%s provider=%s failure=%s", *info, type(exc).__name__)
            else:
                log.info("trace=%s request=%s attempt=%s provider=%s ok", *info)
                self.provider = provider
                if self.on_generation:
                    counts, request, answer = usage[-1] if usage else ((None, None), None, None)
                    elapsed = int((time.monotonic() - start) * 1000)
                    with capture.generation(request, answer):
                        self.on_generation(provider, counts, elapsed)
                return result
            finally:
                anonymizer.trace.reset(marker)
                _wire_usage.reset(token)
            failed(self.trace_id, provider)

    def stream_response(self, *args, **kwargs):
        raise NotImplementedError("Банк использует обычную генерацию и SSE на уровне чата")


async def run(agent, run_input, *, trace_id: str = "", agent_id: str = "", on_generation=None) -> tuple[Any, Provider]:
    model = TurnModel(trace_id, on_generation)
    result = await Runner.run(replace(agent, model=model), run_input,
                              run_config=RunConfig(tracing_disabled=True))
    return result, model.provider
