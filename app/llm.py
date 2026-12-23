"""Сборка агентов на модели из inference-пула + учёт LLM-вызовов сессии.

output_type подключается нестрогой схемой (AgentOutputSchema со
strict_json_schema=False): строгий режим JSON-схем слишком требователен
к локальным и небольшим моделям.

Кто обслужил вызов — решает inference (inference.run): фактический
провайдер и версия модельного слоя пишутся в llm_calls рядом с моделью
и токенами. Отсюда начинаются контроль рантайма и экономика: «та ли
версия отвечает» и «сколько стоит сценарий» считаются по этим строкам.
"""
from __future__ import annotations

import json
import logging

from agents import Agent, AgentOutputSchema, ModelBehaviorError, ModelSettings

from core import config


class InvalidOutput(ValueError):
    """Только ошибка проверки структурированного ответа."""
    provider = None


class CheckedOutput(AgentOutputSchema):
    def validate_json(self, json_str):
        try:
            return super().validate_json(json_str)
        except ModelBehaviorError:
            from pydantic import ValidationError
            # Извлекаем только тип и путь ошибки без текста ответа.
            try:
                self.output_type.model_validate_json(json_str)
            except ValidationError as exc:
                errors = exc.errors(include_input=False, include_context=False)
                raise InvalidOutput(", ".join(
                    f"{e['loc']} {e['type']}" for e in errors[:4])) from None
            raise


def build_agent(name: str, instructions: str, tools: list | None = None, output_type=None):
    """Агент на модели из пула inference; output_type — pydantic-схема или None."""
    schema = CheckedOutput(output_type, strict_json_schema=False) if output_type else None
    return Agent(
        name=name,
        instructions=instructions,
        tools=list(tools or []),
        output_type=schema,
        model=config.MODEL_NAME,
        model_settings=ModelSettings(temperature=config.LLM_TEMPERATURE),
    )


def _attr(raw, key):
    return raw.get(key) if isinstance(raw, dict) else getattr(raw, key, None)


async def run_logged(agent, task, *, trace_id: str = ""):
    """Запись каждой успешной генерации до перехода к следующему шагу агента."""
    from core import usage
    from inference import run, version_of

    last_provider = None

    def record(provider, counts, latency_ms):
        nonlocal last_provider
        last_provider = provider
        name = provider.name
        version = version_of(provider)
        try:
            usage.record((trace_id or None, f"{name}:{agent.name}", provider.model, name,
                          version, *counts, latency_ms))
        except Exception as exc:
            # Ошибка учёта не должна повторно запустить агента или инструмент.
            logging.getLogger(__name__).error("trace=%s provider=%s usage_error=%s",
                                             trace_id, name, type(exc).__name__)
            raise

    try:
        result, _ = await run(agent, task, trace_id=trace_id, agent_id=agent.name, on_generation=record)
    except InvalidOutput as exc:
        exc.provider = last_provider
        raise
    return result


async def run_agent(agent, task: str, *, trace_id: str = "") -> dict:
    """Один запуск агента: доклад + его tool-вызовы для трейса.

    Возвращает {"report", "tools": [{"tool", "args", "result"}], "seconds"}.
    """
    import time

    t0 = time.perf_counter()
    result = await run_logged(agent, task, trace_id=trace_id)

    outputs = {}
    for item in result.new_items:
        if item.type == "tool_call_output_item":
            outputs[_attr(item.raw_item, "call_id")] = item.output

    tools = []
    for item in result.new_items:
        if item.type != "tool_call_item":
            continue
        call_id = _attr(item.raw_item, "call_id")
        args = _attr(item.raw_item, "arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except (TypeError, ValueError):
                args = {"raw": args[:80]}
        output = outputs.get(call_id)
        if isinstance(output, str):
            try:
                output = json.loads(output)
            except (TypeError, ValueError):
                pass
        tools.append(
            {
                "tool": item.tool_name or _attr(item.raw_item, "name"),
                "args": args or {},
                "result": output,
            }
        )

    report = result.final_output
    if not isinstance(report, str):
        report = json.dumps(report, ensure_ascii=False, default=str)
    return {"report": report, "tools": tools, "seconds": time.perf_counter() - t0}
