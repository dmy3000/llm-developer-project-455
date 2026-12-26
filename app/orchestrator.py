"""Оркестратор хода: guardrail → карточка → план → гейт → агенты → редактор.

Ход — один запрос клиента. Пока жива карточка подтверждения, ходом
управляет детерминированный код («да» исполняет, «нет» отменяет, смена
темы обслуживается с живой карточкой) — LLM в этом контуре нет. Обычный
ход: guardrail на входе → план с гейтом → доменные агенты → guardrail на
выходе → ответ. Фронтенд получает события потоком SSE.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable

from app import audit, card_terms, cards, escalation, guardrail_client, idempotency, permissions, planner, transfers
from app.editor import build_editor, editor_task
from app.fees import ambiguous_fee, cash_amount, cash_read, cash_reply, fee_period, service_fee
from app.llm import run_agent
from app.sessions import Session, pep_of
from app.workers import build_workers, action_tools, cards_only, card_list, explicit_action
from app.cards import block_mask
from kb import terms
from inference import anonymizer, degrade, providers

log = logging.getLogger(__name__)
Emit = Callable[[dict], Awaitable[None]]

REFUSAL_UNSAFE = (
    "Не могу выполнить эту просьбу. Если нужен человек — скажите, и я позову оператора."
)
REFUSAL_GUARDRAIL_DOWN_ACTION = (
    "Действия временно недоступны с моей стороны: не работает проверка безопасности. "
    "Могу ответить на вопросы по вашим счетам и картам."
)


def _sources_of(runs: list[dict]) -> list[str]:
    """Источники базы знаний из tool-результатов агентов (для подписи ответа)."""
    found: list[str] = []
    for run in runs:
        for call in run.get("tools", []):
            result = call.get("result")
            if isinstance(result, dict):
                for hit in result.get("results", []):
                    if isinstance(hit, dict) and hit.get("source"):
                        found.append(hit["source"])
    return sorted(set(found))


async def run_turn(session: Session, message: str, emit: Emit, *, pending_id: str | None = None) -> None:
    """Полный ход: guardrail → карточка/план → агенты → guardrail → ответ."""
    from inference.providers import route_turn_async

    # 1) вход guardrail: небезопасная реплика не доходит до LLM
    verdict = await guardrail_client.check(message, mode="input")
    if not verdict.available:
        session.guard_state["ok"] = False  # fail-closed для действий хода
        audit.append(session.user.sub, "guardrail:input", "guardrail_degraded",
                     trace_id=session.trace_id, session_id=session.session_id)
    elif not verdict.safe:
        await route_turn_async(session.trace_id, message, blocked=True)
        session.guard_state["ok"] = False
        audit.append(session.user.sub, "guardrail:input", "guardrail_unsafe",
                     trace_id=session.trace_id, session_id=session.session_id,
                     detail=verdict.category)
        await emit({"type": "reply", "text": REFUSAL_UNSAFE, "sources": []})
        return

    if permissions.foreign_subject(session.allowlist, message):
        await route_turn_async(session.trace_id, message, blocked=True)
        audit.append(session.user.sub, "identity", "denied", trace_id=session.trace_id,
                     session_id=session.session_id, detail="foreign_subject")
        await emit({"type": "reply", "text": "Я не могу предоставить данные другого клиента.", "sources": []})
        return

    session.guard_state["ok"] = verdict.available and verdict.safe
    track = await route_turn_async(session.trace_id, message, blocked=not verdict.available)
    if (getattr(session, "delivery", None) and session.guard_state["ok"] and
            permissions.admit(session.allowlist, "create_ticket", {}).allowed):
        replay = escalation.recover(session)
        if replay:
            await _ticket_reply(session, replay, emit)
            return
    answer = cards.classify_answer(message)
    if answer == "no_handoff":
        await emit({"type": "reply", "text": "Хорошо, оператора не вызываю.", "sources": []})
        return
    if answer == "uncertain" and not cards.active(session):
        answer = cards.classify_answer(message, has_card=False)
    session.guard_state["handoff"] = answer == "operator"
    if answer in {"yes", "no", "operator", "uncertain"}:
        if await _handle_card(session, pending_id, answer, emit, message=message):
            return
    if answer == "operator" and not session.guard_state["ok"]:
        await emit({"type": "reply", "text": REFUSAL_GUARDRAIL_DOWN_ACTION, "sources": []})
        return

    if (answer == "action" and "prepare_block_card" in action_tools(message)
            and not block_mask(message)):
        await emit({"type": "reply", "text": "Укажите последние четыре цифры карты для блокировки.",
                    "sources": []})
        return
    if answer in ("request", "topic") and transfers.ambiguous_cancel(message):
        await emit({"type": "reply", "text": "Уточните, пожалуйста, что именно вы хотите отменить?",
                    "sources": []})
        return
    if answer in ("topic", "request") and ambiguous_fee(message):
        await emit({"type": "reply", "text": "За какой один месяц проверить списание?", "sources": []})
        return
    request = card_terms.reference_request(message) if answer in ("topic", "request") else None
    async def notify(event):
        mode = providers.turn_mode(session.trace_id)
        if event["type"] == "reply" and mode != "none":
            notice = degrade.notice_for(mode, track)
            if notice:
                event = dict(event, text=notice + "\n" + event["text"])
        await emit(event)

    try:
        await providers.begin_hybrid(session.trace_id)
        await _model_turn(session, message, notify, answer, request)
    except (providers.PoolUnavailable, anonymizer.MaskingError) as exc:
        if session.ticket:
            await _ticket_reply(session, session.ticket, emit)
        elif session.candidate:
            await _finish_reply(session, notify, "", [], {})
        elif providers.outage(session.trace_id):
            await _degrade_turn(session, message, pending_id, emit)
        elif isinstance(exc, anonymizer.MaskingError) or providers.turn_mode(session.trace_id) != "ok":
            await emit({"type": "reply", "text": "Сейчас нет безопасного канала для ответа. Попробуйте позже.",
                        "sources": []})
        else:
            raise


async def _ticket_reply(session, result, emit):
    text = result.text()
    if result.ticket_id and session.delivery and session.delivery["automatic"]:
        notice = ("Сейчас модель недоступна. Обращение передано оператору."
                  if len(providers.PROVIDERS) == 1 else degrade.NONE_NOTICE)
        text = f"{notice} Номер тикета — {result.ticket_id}."
        if result.audit_failed:
            text += " Не удалось записать событие аудита."
    await emit({"type": "reply", "text": text, "sources": []})


async def _degrade_turn(session, message, pending_id, emit):
    if not session.guard_state["ok"] or session.action_result is not None:
        await emit({"type": "reply", "text": REFUSAL_GUARDRAIL_DOWN_ACTION, "sources": []})
        return
    if cards.declines_handoff(message) and cards.classify_answer(message) != "operator":
        await emit({"type": "reply", "text": "Сейчас нет доступных моделей. Оператору ничего не передано.",
                    "sources": []})
        return
    if not session.delivery:
        session.delivery = escalation.delivery_for(session, session.trace_id, message, pending_id)
    result = await escalation.request(session, {"subject": "Недоступны модели чата", "note": message},
                                      automatic=True)
    await _ticket_reply(session, result, emit)


async def _model_turn(session, message, emit, answer, request):
    plan = await _plan_of(session, message, emit, intent=answer, request=request)

    if plan.question and not plan.steps:
        await emit({"type": "reply", "text": plan.question, "sources": []})
        return

    cash = cash_amount(message) if [s.agent for s in plan.steps] == ["ops", "kb"] and answer in ("request", "topic") else None
    transfer = transfers.inquiry(message) if answer in ("topic", "request") and not cash else None
    runs = []
    workers = {}
    reference = None
    if request and not request.article:
        # Уточнение тоже проходит выходной Guardrail.
        reference = await card_terms.answer(message, [], request=request)
    elif plan.steps:
        workers = build_workers(session, agent_ids=tuple(dict.fromkeys(s.agent for s in plan.steps)),
                                message=message)
        if (answer == "action" and len(plan.steps) == 1 and plan.steps[0].agent == "actions"
                and session.guard_state["ok"] and session.candidate is None
                and session.action_result is None and session.ticket is None
                and (command := explicit_action(message))):
            name, args = command
            # Те же инструменты с проверкой прав, JWT и PDP. Повтор после отказа запрещён.
            tool = next((t for t in workers["actions"].tools if t.name == name), None)
            if tool is not None:
                await tool.on_invoke_tool(None, json.dumps(args))
                text = ("" if session.candidate else
                        "Не удалось подготовить операцию. Проверьте данные карты и доступность операции.")
                await _finish_reply(session, emit, text, [], {})
                return
        for step in plan.steps:
            task = f"Вопрос клиента: {message}\nЗадача: {step.task}"
            try:
                if answer in ("topic", "request") and len(plan.steps) == 1 and step.agent == "kb":
                    reference = await card_terms.answer(message, workers[step.agent].tools, request=request)
                if (step.agent == "ops" and len(plan.steps) == 1
                        and answer in ("topic", "request") and fee_period(message)):
                    # Проверяем выписку и тариф через те же защищённые инструменты.
                    report = await service_fee(message, [], workers["ops"].tools)
                    reference = {"report": report or "Не удалось проверить комиссию.", "tools": []}
                if transfer:
                    run = await transfers.read(step.agent, workers[step.agent].tools, transfer)
                elif cash:
                    run = await cash_read(step.agent, workers[step.agent].tools, cash)
                else:
                    run = reference or await run_agent(workers[step.agent], task, trace_id=session.trace_id)
                if step.agent == "data" and len(plan.steps) == 1 and cards_only(message):
                    reference = run = await card_list(run, workers[step.agent].tools)
            except Exception as exc:
                # После обращения итог операции уже известен, даже если генерация оборвалась.
                if session.ticket is None:
                    raise
                log.warning("trace=%s ticket_agent_error=%s", session.trace_id, type(exc).__name__)
                break
            if session.ticket is not None:
                break
            runs.append({"agent": step.agent, "task": step.task, **run})
            if session.candidate is not None:
                break  # карточка создана — ход завершаем: ждём подтверждение

    if session.ticket is not None or (
        not session.candidate and any(s.agent == "tickets" for s in plan.steps)
    ):
        result = session.ticket
        reserve = result is None
        if result is None and answer == "operator":
            result = await escalation.request(session, {"subject": "Обращение к оператору", "note": message})
        text = result.text() if result else "Передача оператору не выполнена."
        reply = {"type": "reply", "text": text, "sources": []}
        if getattr(session, "kb_searches", None) is not None:
            reply["handoff_path"] = "reserve" if reserve else "agent"
        await emit(reply)
        return

    sources = _sources_of(runs)
    reply_text = reference["report"] if reference else None
    evidence = {}
    if transfer:
        reply_text, matched = transfers.reply(runs, transfer, session.user.sub)
        if getattr(session, "kb_searches", None) is not None:
            evidence["transfer_txn"] = matched
    elif cash:
        reply_text, matched = cash_reply(runs, cash)
        if getattr(session, "kb_searches", None) is not None:
            evidence["cash_txn"] = matched
    elif "ops" in workers and not reference:
        reply_text = await service_fee(message, runs, workers["ops"].tools)
        if reply_text is not None:
            # Ответ составлен по выписке и тарифу, без материалов поиска.
            sources = []
    if reply_text is None:
        editor_run = await run_agent(build_editor(session), editor_task(message, runs), trace_id=session.trace_id)
        reply_text = editor_run["report"]
    if any(run["agent"] == "actions" for run in runs) and session.candidate is None:
        if not session.guard_state["ok"]:
            reply_text = REFUSAL_GUARDRAIL_DOWN_ACTION
        elif not session.allowlist.write_ops:
            reply_text = "У вас есть доступ только к чтению. Для изменений обратитесь к оператору."
        elif not any(t["tool"].startswith("prepare_") for r in runs for t in r["tools"]):
            reply_text = "Операция не подготовлена. Уточните действие и данные для него."
    await _finish_reply(session, emit, reply_text, sources, evidence)


async def _finish_reply(session, emit, reply_text, sources, evidence):
    # 2) выход guardrail: ответ и карточка проверяются до показа
    fresh = session.candidate
    out_text = reply_text + ("\n" + json.dumps(fresh.view, ensure_ascii=False) if fresh else "")
    out_verdict = await guardrail_client.check(out_text, mode="output")
    if out_verdict.available and not out_verdict.safe:
        if fresh:
            cards.settle(session, fresh, "denied")
        audit.append(session.user.sub, "guardrail:output", "guardrail_unsafe",
                     trace_id=session.trace_id, session_id=session.session_id,
                     detail=out_verdict.category)
        await emit({"type": "reply", "text": REFUSAL_UNSAFE, "sources": []})
        return
    if not out_verdict.available:
        audit.append(session.user.sub, "guardrail:output", "guardrail_degraded",
                     trace_id=session.trace_id, session_id=session.session_id,
                     detail="fail-closed: действие не показано" if fresh else "чтение продолжено")
        if fresh:
            cards.settle(session, fresh, "denied")
            await emit({"type": "reply", "text": REFUSAL_GUARDRAIL_DOWN_ACTION, "sources": []})
            return

    if fresh:
        published = cards.publish(session, fresh)
        if not published or published.pending_id != fresh.pending_id:
            await emit({"type": "reply", "text": "Карточка устарела. Запросите действие снова.", "sources": []})
            return
        await _show_card(published, emit)
        # На стадии Prepare модель не может подтвердить исполнение операции.
        reply_text = "Операция пока не выполнена. Проверьте данные в карточке и подтвердите или отмените действие."
    await emit({"type": "reply", "text": reply_text, "sources": sources, **evidence})


async def _show_card(card, emit: Emit):
    await emit({"type": "card", "pending_id": card.pending_id, "card": card.public_view(card.ttl_sec)})


async def _handle_card(session: Session, pending_id, answer: str, emit: Emit, *, message="") -> bool:
    card = cards.active(session)
    if answer == "operator" and not card and pending_id is None:
        return False
    reply = {"type": "reply", "sources": []}
    if not card or (pending_id is not None and pending_id != card.pending_id):
        reply["text"] = "Нет подходящей карточки. Запросите операцию заново."
        if pending_id and cards.is_closed(session, pending_id):
            reply["resolved_pending_id"] = pending_id
        elif not card and not pending_id and answer == "uncertain":
            reply["text"] = "Уточните, пожалуйста, что вы хотите сделать."
    elif answer == "uncertain":
        reply["text"] = "Уточните решение. Подтвердите действие или отмените его кнопкой."
    elif pending_id is None:
        if session.guard_state["ok"]:
            await _show_card(card, emit)
            reply["text"] = "Проверьте карточку и выберите действие кнопкой."
        else:
            reply["text"] = REFUSAL_GUARDRAIL_DOWN_ACTION
    elif answer == "operator":
        if not session.guard_state["ok"]:
            reply["text"] = REFUSAL_GUARDRAIL_DOWN_ACTION
        else:
            details = {
                "subject": f"эскалация: {card.action}",
                "note": f"причина: user_asked_operator; карточка: {json.dumps(card.view, ensure_ascii=False)}",
            }
            if cards.profile_help(message):
                details = {"subject": "Проблема входа в профиль", "note": message}
            result = await escalation.request(session, details, card)
            reply["text"] = result.text()
            if cards.is_closed(session, card.pending_id):
                reply["resolved_pending_id"] = card.pending_id
                reply["text"] += " Карточка закрыта. Банковское действие не выполнено."
    else:
        if answer == "yes":
            await emit({"type": "plan", "agents": [f"проверка подтверждения: {card.action}"], "dropped": []})
        result = await decide(session, pending_id, answer, input_ok=session.guard_state["ok"])
        reply["text"] = result["text"]
        if result["outcome"] != "no_card" or cards.is_closed(session, pending_id):
            reply["resolved_pending_id"] = card.pending_id
    await emit(reply)
    return True


async def decide(session: Session, pending_id: str, answer: str, *, input_ok: bool) -> dict:
    """Обе точки входа работают под блокировкой сессии."""
    card = cards.active(session)
    missing = {"outcome": "no_card", "text": "Карточка не найдена или истекла — попросите заново."}
    if not card or card.pending_id != pending_id:
        return missing
    if answer == "no":
        cards.settle(session, card, "rejected")
        audit.append(session.user.sub, card.action, "rejected_by_user",
                     trace_id=session.trace_id, session_id=session.session_id, args=card.details)
        return {"outcome": "rejected", "text": "Хорошо, отменяю. Ничего не изменено."}
    if answer != "yes":
        raise ValueError("Неизвестное решение")

    session.guard_state["ok"] = False
    data = {"action": card.action, "details": card.details, "view": card.view}
    verdict = await guardrail_client.check(json.dumps(data, ensure_ascii=False), mode="input") if input_ok else None
    if not verdict or not verdict.available or not verdict.safe:
        cards.settle(session, card, "denied")
        unsafe = verdict is not None and verdict.available
        audit.append(session.user.sub, card.action, "guardrail_unsafe" if unsafe else "guardrail_degraded",
                     trace_id=session.trace_id, session_id=session.session_id, detail="confirmation")
        return {"outcome": "denied", "text": REFUSAL_UNSAFE if unsafe else REFUSAL_GUARDRAIL_DOWN_ACTION}
    current = cards.active(session)
    if not current or current.pending_id != pending_id or current.details != card.details or current.action != card.action:
        return missing
    session.guard_state["ok"] = True
    outcome, text = await _execute(session, current)
    return {"outcome": outcome, "text": text}


async def execute_pending(session: Session, card) -> str:
    """«Да» → PDP (ConfirmCard → Execute) → исполнение с idempotency key."""
    _, text = await _execute(session, card)
    return text


async def _execute(session: Session, card) -> tuple[str, str]:
    pep = pep_of(session)
    confirm_decision = await pep.confirm(card)
    if not confirm_decision.allowed:
        reason = confirm_decision.reason
        state = "expired" if reason in ("confirmation_expired", "card_not_prepared") else "denied"
        cards.settle(session, card, state)
        audit.append(session.user.sub, card.action, "denied",
                     trace_id=session.trace_id, session_id=session.session_id,
                     args=card.details, detail=f"pdp ConfirmCard {reason}")
        if reason == "confirmation_expired":
            return "denied", "Подтверждение истекло — попросите операцию заново, оформлю свежую карточку."
        if reason == "card_not_prepared":
            return "denied", "Карточка не найдена — операцию нужно запросить заново."
        if reason == "pdp_unavailable":
            return "denied", ("Действия временно недоступны с моей стороны: не работает проверка прав. "
                    "Могу ответить на вопросы или позвать оператора.")
        return "denied", f"Подтверждение не принято: {reason}."

    execute_decision = await pep.execute(card)
    if not execute_decision.allowed:
        cards.settle(session, card, "denied")
        reason = execute_decision.reason
        audit.append(session.user.sub, card.action, "denied",
                     trace_id=session.trace_id, session_id=session.session_id,
                     args=card.details, detail=f"pdp Execute {reason}")
        if reason == "session_limit":
            return "denied", ("Лимит исчерпан: не более двух операций изменения данных за сессию. "
                    "Могу позвать оператора — скажите, если нужно.")
        return "denied", f"Действие не прошло проверку прав: {reason}."

    cards.settle(session, card, "confirmed")
    key = f"{card.action}:{card.pending_id}"
    stored = await idempotency.execute(
        key, card.sub, card.action,
        lambda: session.pool.call(
            "actions",
            "execute_action",
            {
                "sub": card.sub,
                "action": card.action,
                "details_json": json.dumps(card.details, ensure_ascii=False),
                "pending_id": card.pending_id,
                "idempotency_key": key,
            },
        ),
    )
    result = stored.result
    outcome = result.get("outcome") or result.get("error") or "error"

    audit_args = {**card.details, "pending_id": card.pending_id}
    if stored.duplicate:
        audit.append(card.sub, card.action, "duplicate_suppressed",
                     trace_id=session.trace_id, session_id=session.session_id,
                     args=audit_args, idempotency_key=key)
        return "duplicate", "Эта операция уже исполнена — повтор не выполнялся."
    if outcome in ("executed", "toggled", "updated"):
        audit.append(card.sub, card.action, "executed",
                     trace_id=session.trace_id, session_id=session.session_id,
                     args=audit_args, before=result.get("before"), after=result.get("after"),
                     idempotency_key=key)
        view = card.public_view(ttl_sec=0)
        return "confirmed", f"Готово: {view.get('что', card.action)} выполнено."
    if outcome in ("card_already_blocked", "same_limit"):
        # состояние изменилось между prepare и «да»: честно докладываем
        audit.append(card.sub, card.action, "rejected_by_state",
                     trace_id=session.trace_id, session_id=session.session_id,
                     args=audit_args, detail=outcome)
        state_text = ("карта уже заблокирована." if outcome == "card_already_blocked"
                      else "такой лимит уже стоит.")
        return "denied", f"Пока ждали подтверждения, состояние изменилось: {state_text}"
    if outcome == "unknown_sub":
        audit.append(card.sub, card.action, "denied",
                     trace_id=session.trace_id, session_id=session.session_id,
                     args=audit_args, detail="unknown_sub")
        return "denied", "Действие не выполнено: клиент не найден."
    audit.append(card.sub, card.action, "rejected_by_contract",
                 trace_id=session.trace_id, session_id=session.session_id,
                 args=audit_args, detail=outcome)
    return "denied", f"Операция не состоялась: {outcome}."


async def _plan_of(session: Session, message: str, emit: Emit, *, intent: str,
                   request: terms.CardTerms | None = None):
    """План хода с гейтом: что отброшено — видно в событии плана."""
    if session.planner is None:
        session.planner = planner.build_planner()
    # Уточнение правил поиска перевода относится только к текущей реплике.
    transfer = intent in ("topic", "request") and transfers.inquiry(message)
    agent = planner.build_planner(transfer=True) if transfer else session.planner
    if intent == "operator" and cards.profile_help(message):
        agent = planner.build_planner(profile=True)
    raw_plan, session.thread = await planner.next_plan(
        agent, session.thread, message, trace_id=session.trace_id
    )
    # Название продукта может совпасть с банковским термином («Лимит»).
    # Для одиночного вопроса об условиях не запрашиваем личные данные.
    if intent in ("topic", "request") and (request or terms.resolve(message)):
        step = planner.Step(agent="kb", task=message, why="условия продукта", action=False)
        raw_plan = planner.Plan(steps=[step], question=None)
    elif intent in ("topic", "request") and planner.needs_limit_card(message):
        # Не даём агенту подставить пример из инструкции вместо маски клиента.
        raw_plan = planner.Plan(steps=[], question=(
            "Для какой карты показать лимиты переводов? Укажите только последние четыре цифры."))
    elif intent in ("topic", "request") and fee_period(message):
        step = planner.Step(agent="ops", task=message, why="выписка и тариф", action=False)
        raw_plan = planner.Plan(steps=[step], question=None)
    elif intent in ("topic", "request") and (cash_amount(message) or transfer):
        raw_plan = planner.Plan(steps=[
            planner.Step(agent=agent, task=message, why=why, action=False)
            for agent, why in (("ops", "выписка"), ("kb", "правила операции"))], question=None)
    plan, dropped = planner.gate(raw_plan, intent=intent)

    agents = [f"{s.agent}: {s.task}" for s in plan.steps]
    for reason in dropped:
        session.note(f"plan_dropped:{reason}")
    await emit({
        "type": "plan",
        "agents": agents or ["без агентов"],
        "dropped": dropped,
        "question": plan.question,
    })
    return plan
