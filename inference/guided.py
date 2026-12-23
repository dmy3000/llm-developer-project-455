"""Структурированный ответ локальной модели с однократным резервным запросом."""
from __future__ import annotations

import json
import os
import re
import time
from urllib.parse import urlparse

import jsonschema

from core import capture, config
from inference.providers import _counts, httpx

ENABLED = True


def _client_config() -> tuple[str, str, str]:
    base = os.getenv("LLM_LOCAL_BASE_URL", "").strip()
    stack = os.getenv("LLM_LOCAL_STACK", "").strip().lower() or {
        1234: "lmstudio", 11434: "ollama", 8000: "vllm",
    }.get(urlparse(base).port, "llama.cpp")
    return base, os.getenv("LLM_LOCAL_API_KEY", "").strip(), stack


def _loads(content: str) -> dict:
    if not isinstance(content, str):
        raise ValueError("Нет текста ответа")
    block = re.fullmatch(r"\s*```(?:json)?\s*(.*?)\s*```\s*", content, re.I | re.S)
    def reject_number(_):
        raise ValueError("Недопустимое число JSON")

    value = json.loads(block[1] if block else content, parse_constant=reject_number)
    if not isinstance(value, dict):
        raise ValueError("Ожидался JSON-объект")
    return value


def _unsupported(response):
    if response.status_code != 400:
        return False
    try:
        body = response.json()
    except ValueError:
        body = response.text
    if isinstance(body, dict):
        body = body.get("error", body)
    if isinstance(body, dict):
        body = " ".join(str(body.get(k, "")) for k in ("message", "code", "param"))
    text = str(body).lower().replace("_", " ")
    return (("json schema" in text or "response format" in text)
            and any(s in text for s in ("not supported", "unsupported", "does not support", "unknown parameter"))
            and "invalid schema" not in text)


async def guided_chat(messages: list[dict], schema: dict, *, on_generation=None, normalize=None,
                      model=None, strict=False) -> dict:
    base, key, _ = _client_config()
    if model is None:
        model = os.getenv("LLM_LOCAL_MODEL", "").strip()
    if not model or not base:
        raise ValueError("Не задана локальная модель или адрес")
    payload = dict(model=model, messages=messages, temperature=config.LLM_TEMPERATURE,
                   response_format={"type": "json_schema", "json_schema": {
                       "name": "output", "strict": True, "schema": schema}})
    url = base.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with httpx.AsyncClient(trust_env=False, timeout=180, headers=headers) as client:
        start = time.monotonic()
        response = await client.post(url, json=payload)
        fallback = _unsupported(response)
        if fallback and not strict:
            del payload["response_format"]
            payload["messages"] = [*messages, {"role": "user", "content":
                "Верни только JSON по схеме " + json.dumps(schema, ensure_ascii=False)}]
            response = await client.post(url, json=payload)
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, dict) or data.get("model") != model:
        raise ValueError("Ответ другой модели")
    if on_generation:
        choices = data.get("choices")
        answer = (choices[0].get("message") if isinstance(choices, list) and len(choices) == 1
                  and isinstance(choices[0], dict) else None)
        with capture.generation(payload, answer):
            on_generation(_counts(data.get("usage")), int((time.monotonic() - start) * 1000), fallback)
    choices = data.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise ValueError("Нет однозначного ответа модели")
    message = choices[0].get("message")
    if (not isinstance(message, dict) or message.get("refusal") or message.get("tool_calls")
            or choices[0].get("finish_reason") not in (None, "stop")):
        raise ValueError("Не получен полный структурированный ответ")
    value = _loads(message.get("content"))
    if normalize:
        value = normalize(value)
    try:
        jsonschema.validate(value, schema)
    except jsonschema.ValidationError:
        raise ValueError("Ответ не соответствует схеме") from None
    return value
