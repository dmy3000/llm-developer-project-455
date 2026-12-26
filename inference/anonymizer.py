"""Маскирование копии банковского контекста на границе облачного клиента."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from contextvars import ContextVar
from types import SimpleNamespace

from services import store

trace = ContextVar("mask_trace", default="")
_outbound = ContextVar("masked_messages", default=None)
log = logging.getLogger(__name__)
# В демо-базе есть только короткие имена. Полная запись для учебной проверки.
TRAINING_NAME = "Соколова Анна Петровна"
_EMAIL = re.compile(r"[\w.+%-]+@[\w.-]+\.[\w-]+", re.I)
# Длинные номера разбираются до телефонов. Не захватываем соседние дату и сумму.
_NUMBER = re.compile(
    r"(?<!\d)(?P<account>\d(?:[ \u00a0\u202f-]?\d){19})(?!\d)"
    r"|(?<!\d)(?P<card>\d(?:[ \u00a0\u202f-]?\d){12,18})(?!\d)"
    r"|(?<!\d)(?P<phone>(?:\+?[78][\s-]*\(?\d{3}|\(?[349]\d{2})\)?"
    r"[\s-]*\d{3}[\s-]*\d{2}[\s-]*\d{2})(?!\d)"
)


class MaskingError(ValueError):
    """Сбой защиты не является сетевым сбоем, повторять отправку нельзя."""


def vocabulary(names=None):
    if names is None:
        try:
            names = store.clients_all_names()
        except Exception:
            raise MaskingError("Не удалось загрузить словарь") from None
    if not isinstance(names, list) or not names or any(
        not isinstance(n, str) or not n.strip() for n in names
    ):
        raise MaskingError("Повреждён словарь")
    return sorted({TRAINING_NAME, *(" ".join(n.split()) for n in names)})


def _forms(word):
    """Регулярные склонения имён учебного словаря, без поиска по подстроке."""
    lower = word.casefold()
    if lower.endswith("а"):
        genitive = "и" if lower.endswith(tuple(c + "а" for c in "гкхжчшщ")) else "ы"
        return {word, *(word[:-1] + x for x in (genitive, "е", "у", "ой", "ою"))}
    if re.fullmatch(r"[а-яё]+[бвгджзклмнпрстфхцчшщ]", lower):
        return {word, *(word + x for x in ("а", "у", "ом", "е"))}
    return {word}


def _redactor(names):
    def variants(word):
        return "(?:" + "|".join(map(re.escape, sorted(_forms(word), key=len, reverse=True))) + ")"

    words = {part for name in names for part in [name, *name.split()]}
    pattern = "|".join(r"\s+".join(map(variants, n.split())) for n in sorted(words, key=len, reverse=True))
    person = re.compile(r"(?<!\w)(?:" + pattern + r")(?!\w)", re.I)

    def redact(text):
        if not isinstance(text, str):
            raise MaskingError("Ожидался текст")
        text = _EMAIL.sub("[EMAIL]", text)
        text = _NUMBER.sub(lambda m: "[" + m.lastgroup.upper() + "]", text)
        return person.sub("[NAME]", text)

    return redact


def mask_text(text: str, *, names=None) -> str:
    return _redactor(vocabulary(names))(text)


def _clean(value, redact):
    if isinstance(value, str):
        if re.search(r"\\u[0-9a-fA-F]{4}", value):
            # Вложенный JSON может содержать экранированное ФИО.
            return _json_text(value, redact)
        return redact(value)
    if isinstance(value, list):
        return [_clean(v, redact) for v in value]
    if isinstance(value, dict):
        if any(not isinstance(k, str) or redact(k) != k for k in value):
            raise MaskingError("Небезопасное поле")
        return {k: _clean(v, redact) for k, v in value.items()}
    if value is None or isinstance(value, (bool, float, int)) and redact(str(value)) == str(value):
        return value
    raise MaskingError("Неподдерживаемое значение")


def _json_text(text, redact):
    try:
        body = json.loads(text)
        if not isinstance(body, (dict, list)):
            raise MaskingError()
        return json.dumps(_clean(body, redact), ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError):
        raise MaskingError("Не удалось безопасно обработать JSON") from None


def check_request(body: bytes, *, required=False):
    """После сериализации SDK проверяем и служебные поля, и фактическую историю."""
    expected = _outbound.get()
    if required and (expected is None or os.getenv("ANONYMIZE_CLOUD", "1") == "0"):
        raise MaskingError("Не подтверждена защита облачного запроса")
    if expected is None:
        return
    messages, redact = expected
    request = json.loads(body)
    if request.pop("messages", None) != messages or _clean(request, redact) != request:
        raise MaskingError("Неожиданный контекст облачного вызова")


def mask_messages(messages: list[dict], *, names=None) -> list[dict]:
    redact = _redactor(vocabulary(names))
    if not isinstance(messages, list) or not messages:
        raise MaskingError("Ожидался контекст")
    result = []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") not in (
            "user", "assistant", "system", "developer", "tool", "function"
        ):
            raise MaskingError("Неподдерживаемая роль")
        copy = dict(msg)
        content = msg.get("content")
        if isinstance(content, str):
            if (content.lstrip().startswith(("{", "[")) and
                    (msg["role"] in ("tool", "function") or "\\u" in content)):
                copy["content"] = _json_text(content, redact)
            else:
                copy["content"] = redact(content)
        elif isinstance(content, list):
            if not all(isinstance(part, dict) and part.get("type") == "text"
                       and set(part) == {"type", "text"} and isinstance(part["text"], str)
                       for part in content):
                raise MaskingError("Неподдерживаемая часть сообщения")
            copy["content"] = _clean(content, redact)
            joined = "".join(part["text"] for part in copy["content"])
            if redact(joined) != joined:
                raise MaskingError("Персональные данные на границе частей")
        elif content is not None or not msg.get("tool_calls"):
            raise MaskingError("Неподдерживаемое сообщение")
        if "tool_calls" in msg:
            calls = []
            for call in msg["tool_calls"]:
                if not isinstance(call, dict) or call.get("type") != "function":
                    raise MaskingError("Неподдерживаемый инструмент")
                fn = call["function"]
                args = _json_text(fn["arguments"], redact)
                calls.append({**call, "function": {**fn, "arguments": args}})
            copy["tool_calls"] = calls
        if set(copy) - {"role", "content", "name", "tool_call_id", "tool_calls", "refusal"}:
            raise MaskingError("Неподдерживаемое поле сообщения")
        if copy.get("refusal"):
            copy["refusal"] = redact(copy["refusal"])
        # Не переписываем идентификаторы и имена функций при совпадении с PII.
        if _clean(copy, redact) != copy:
            raise MaskingError("Небезопасные служебные поля")
        result.append(copy)
    return result


class MaskedAsyncOpenAI:
    """Чат использует только chat.completions.create, base_url и close."""

    def __init__(self, client):
        # Отладка SDK до обёртки может вывести исходные сообщения и заголовки.
        for name in ("openai.agents", "openai._base_client"):
            sdk_log = logging.getLogger(name)
            if sdk_log.level < logging.WARNING:
                sdk_log.setLevel(logging.WARNING)
        self._client = client
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    @property
    def base_url(self):
        return self._client.base_url

    async def close(self):
        await self._client.close()

    async def _create(self, *, messages, **kwargs):
        try:
            # SDK объединяет extra_body с готовым запросом после обёртки.
            if (any(kwargs.get(k) for k in ("extra_body", "extra_query", "metadata", "user", "prediction"))
                    or set(kwargs.get("extra_headers") or {}) - {"User-Agent"}):
                raise MaskingError("Дополнительный контекст запрещён")
            names = await asyncio.to_thread(vocabulary)
            masked = mask_messages(messages, names=names)
        except Exception:
            raise MaskingError("Облачная отправка остановлена до передачи данных") from None
        if os.getenv("ANONYMIZE_LOG") == "1":
            # Штатный make api использует уровень warning.
            log.warning("trace=%s masked=%s", trace.get(), json.dumps(masked, ensure_ascii=False))
        token = _outbound.set((masked, _redactor(names)))
        try:
            return await self._client.chat.completions.create(messages=masked, **kwargs)
        finally:
            _outbound.reset(token)
