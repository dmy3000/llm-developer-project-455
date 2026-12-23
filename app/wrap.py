"""Обёртки MCP-инструментов для агентов: вызов с JWT + учёт трейса.

Два приёма, которые здесь живут:

  машинно-читаемая ошибка  MCPError от action-MCP (код + data с подсказками
                           available/matches/current) превращается в JSON
                           tool-результат — модель исправляет свой вызов,
                           а не роняет сессию;
  крючок prepare           успешный prepare_* создаёт карточку подтверждения,
                           допущенную политикой (app.cards + PEP): модель
                           видит «карточка готова, спроси подтверждение»,
                           но исполнить сама не может.

Барьеры прав: wrap_tools фильтрует набор по allowlist (барьер 1), admit
проверяет операцию в момент вызова (барьер 2). Каждый tool-вызов модели
пишется в tool_calls, каждый отказ — в аудит.
"""
from __future__ import annotations

import json
import re

from agents import FunctionTool
from agents.run_context import RunContextWrapper
from mcp.shared.exceptions import MCPError

from app import audit, cards, escalation, permissions
from app.sessions import Session, pep_of


def wrap_mcp_tool(session: Session, name: str, *, message: str | None = None) -> FunctionTool:
    """Обёртка одного MCP-инструмента для агента этой сессии."""

    async def invoke(ctx: RunContextWrapper, input_json: str) -> str:
        import time

        t0 = time.perf_counter()

        def log_call(args: dict, outcome: str) -> None:
            """Каждый tool-вызов модели — в tool_calls (трейс контура)."""
            from core import db

            db.execute(
                "insert into tool_calls(trace_id, tool, args, outcome, latency_ms)"
                " values (%s, %s, %s, %s, %s)",
                (
                    session.trace_id or None, name,
                    json.dumps(args, ensure_ascii=False)[:400], outcome,
                    int((time.perf_counter() - t0) * 1000),
                ),
            )

        try:
            args = json.loads(input_json) if input_json and input_json.strip() else {}
        except (TypeError, ValueError):
            log_call({}, "bad_arguments")
            return json.dumps(
                {"error": "bad_arguments", "detail": "аргументы — не JSON; повтори вызов по схеме"},
                ensure_ascii=False,
            )
        # барьер 2: допуск операции в момент вызова, до ухода на сервер
        decision = permissions.admit(session.allowlist, name, args)
        if not decision.allowed:
            log_call(args, f"denied:{decision.reason[:40]}")
            audit.append(
                session.user.sub, name, "denied",
                trace_id=session.trace_id, session_id=session.session_id,
                args=args, detail=f"barrier=2 {decision.reason}",
            )
            return json.dumps(
                {"error": "denied", "reason": decision.reason,
                 "detail": "операция недоступна этому пользователю; предложи оператора, если нужно"},
                ensure_ascii=False,
            )
        if (name.startswith("prepare_") or name == "create_ticket") and not session.guard_state.get("ok"):
            log_call(args, "denied:guardrail")
            return json.dumps({"error": "guardrail_unavailable"})
        if name == "prepare_block_card" and message is not None:
            mask = cards.block_mask(message)
            if not mask or re.sub(r"\D", "", str(args.get("mask", ""))) != mask:
                log_call({}, "unconfirmed_mask")
                return json.dumps({"error": "unconfirmed_mask", "matches": "уточните маску у клиента"})
        if name == "prepare_contacts_update" and message is not None:
            from inference.providers import TRACE_PROVIDERS
            if TRACE_PROVIDERS.get(session.trace_id) == "cloud":
                # Облако видит только маркеры. Восстанавливаем ровно один контакт из текущей реплики.
                for field, pattern in (("email", r"[\w.+%-]+@[\w.-]+\.[\w-]+"),
                                       ("phone", r"(?<!\d)\+?[78](?:[ ()-]*\d){10}(?!\d)")):
                    value = args.get(field)
                    if not value:
                        continue
                    matches = re.findall(pattern, message)
                    if len(matches) != 1 or value not in (matches[0], f"[{field.upper()}]"):
                        log_call({}, "ambiguous_contact")
                        return json.dumps({"error": "ambiguous_contact"})
                    args[field] = matches[0]
        if name == "create_ticket":
            result = await escalation.request(session, args)
            log_call(args, "ok" if result.ticket_id else result.outcome)
            return json.dumps(result.tool_result(), ensure_ascii=False)
        if name.startswith("prepare_"):
            async with session.action_lock:
                if session.ticket is not None:
                    return json.dumps({"error": "action_already_requested"})
                if session.action_result is not None:
                    previous, arguments, reply = session.action_result
                    if (previous, arguments) == (name, args):
                        return reply
                    return json.dumps({"error": "action_already_requested"})
                reply = await call(args, log_call)
                if "error" not in json.loads(reply):
                    session.action_result = (name, args, reply)
                return reply
        return await call(args, log_call)

    async def call(args, log_call):
        session.note(name)
        try:
            result = await session.pool.call(session.pool.resource_of(name), name, args)
        except MCPError as e:
            data = e.data if isinstance(e.data, dict) else {}
            log_call(args, str(getattr(e, "message", "tool_error"))[:40])
            return json.dumps(
                {"error": getattr(e, "message", "tool_failed")[:60], **data},
                ensure_ascii=False,
            )
        except Exception:
            log_call(args, "tool_failed")
            raise

        # MCP может вернуть прикладную ошибку внутри успешного ответа.
        try:
            result = await _maybe_create_card(session, name, result)
        except Exception:
            log_call(args, "tool_failed")
            raise
        if name == "search_kb":
            result = result.copy()
            mode = result.pop("search_mode", None)
        if result.get("card_denied"):
            log_call(args, "denied:pdp")
        elif "error" in result or "raw" in result or result.get("ok") is False:
            log_call(args, "tool_error")
        else:
            log_call(args, "ok")
            if name == "search_kb" and getattr(session, "kb_searches", None) is not None:
                # Только коды каталога в исходном порядке, до отбора статьи для ответа.
                from core.config import ROOT
                known = {p.stem for p in (ROOT / "data" / "kb").glob("*.md")}
                hits = result.get("results")
                sources = [h.get("source") for h in hits[:2] if isinstance(h, dict)] if isinstance(hits, list) else []
                session.kb_searches.append({
                    "trace_id": session.trace_id,
                    "mode": mode if mode in ("pgvector", "lexical") else None,
                    "sources": [s for s in sources if isinstance(s, str) and s in known],
                })
        return json.dumps(result, ensure_ascii=False)

    schema = session.pool.tool_schema(name)
    if name == "create_ticket" and "delivery" in schema.get("properties", {}):
        schema = dict(schema, properties={k: v for k, v in schema["properties"].items() if k != "delivery"})
    return FunctionTool(
        name=name,
        description=session.pool.tool_description(name),
        params_json_schema=schema,
        on_invoke_tool=invoke,
    )


async def _maybe_create_card(session: Session, name: str, result: dict) -> dict:
    """Успешный prepare_* → карточка подтверждения, допущенная политикой.

    Карточку создаёт код, но существовать она может только с Allow от
    PDP: Deny — карточки нет, модель получает отказ с причиной.
    """
    if not name.startswith("prepare_") or not (isinstance(result, dict) and result.get("ok")):
        return result
    card = cards.create(session, result["action"], result["details"], result["view"], staged=True)
    decision = await pep_of(session).prepare(card)
    if not decision.allowed:
        cards.settle(session, card, "denied")
        audit.append(
            session.user.sub, card.action, "denied",
            trace_id=session.trace_id, session_id=session.session_id,
            args=card.details, detail=f"pdp Prepare {decision.reason}",
        )
        return {
            "card_denied": True,
            "reason": decision.reason,
            "next": "честно перескажи пользователю, что операция не прошла проверку прав; "
            "предложи оператора, если он настаивает",
        }
    return {
        "card_created": True,
        "card": card.public_view(ttl_sec=120),
        "next": "перескажи карточку пользователю и спроси подтверждение «да/нет»; "
        "сам ты исполнить не можешь — исполнение после «да»",
    }


def wrap_tools(session: Session, names: list[str], *, message: str | None = None) -> list[FunctionTool]:
    """Барьер 1: собрать обёртки только для инструментов allowlist сессии."""
    known = set(session.pool.tool_names())
    visible = set(permissions.visible_tools(session.allowlist, sorted(known)))
    return [wrap_mcp_tool(session, n, message=message) for n in names if n in visible]
