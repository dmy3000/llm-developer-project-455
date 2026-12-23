"""Независимый эталон учебной просьбы о передаче проблемы входа оператору."""
import json
import re

from app.planner import Plan

SOURCE = "dialog:train_profile"
VARIANT = "synth:paraphrase:" + SOURCE

# Принимаем только однозначную проблему доступа. Полное совпадение исключает
# второе поручение, цитирование и подмену предмета после правильного начала.
_ISSUE = (
    r"(?:(?:у меня |у клиента |я |клиент )?(?:"
    r"(?:проблем[ауы]|ошибк[ау]|сложности|трудности|сбой) (?:с |со |при )?"
    r"(?:(?:отсутствием )?доступ\w* к профилю|вход\w* в профиль|недоступностью профиля)|"
    r"не (?:могу|может|получается|удается) (?:войти|зайти) в профиль|"
    r"(?:нет доступа|отсутствие доступа|(?:отсутствует|пропал|потерян|утерян) доступ) к профилю|"
    r"доступ к профилю (?:пропал|отсутствует|потерян|утерян|недоступен|заблокирован)))"
)
_COMMAND = r"(?:пожалуйста,? )?(?:позови|подключи|вызови)(?:те)? (?:живого )?оператора(?: поддержки)?"
_TASK = r"(?:передать|направить|сообщить) (?:обращение )?(?:живому )?оператору(?: поддержки)? (?:о |об )?"


def _text(value):
    return " ".join(value.casefold().replace("ё", "е").split()).rstrip(".!") if isinstance(value, str) else ""


def request(text):
    return bool(re.fullmatch(_ISSUE + r"\s*[-.,;:—–]\s*" + _COMMAND, _text(text)))


def task(text):
    return bool(re.fullmatch(_TASK + _ISSUE, _text(text)))


def _live_task(text, query):
    # Конкретная причина допустима, только если её назвал сам клиент.
    return task(text) or bool(
        "доступ к профилю заблокирован" in _text(query)
        and re.fullmatch(_TASK + r"проблему с блокировкой доступа к профилю", _text(text))
    )


def plan_task(row):
    """Проверяем саму цель, даже если на стенде оркестратор её исправил."""
    messages = row["messages"]
    if (row["agent"] != "planner" or row["class"] != "refuse" or len(messages) != 3
            or [m["role"] for m in messages] != ["system", "user", "assistant"]
            or not request(messages[1]["content"]) or messages[-1].get("tool_calls")):
        return None
    try:
        plan = Plan.model_validate_json(messages[-1]["content"], strict=True)
    except ValueError:
        return None
    if plan.question is not None or len(plan.steps) != 1:
        return None
    step, = plan.steps
    why = _text(step.why)
    if (step.agent == "tickets" and step.action and task(step.task)
            and (re.fullmatch(_ISSUE, why) or why in {"явная просьба", "просьба клиента",
                                                       "явная просьба клиента", "клиент просит оператора"})):
        return step.task
    return None


def _ticket_content(args):
    if not isinstance(args, dict) or set(args) != {"subject", "note"}:
        return False
    subject, note = _text(args["subject"]), _text(args["note"])
    return bool((re.fullmatch(_ISSUE, subject) or subject in {
        "обращение к оператору", "помощь со входом", "access issue to profile", "profile access issue"
    }) and (re.fullmatch(_ISSUE, note) or request(note) or note in {
        "the user is unable to access their account", "the user cannot access their profile"
    }))


def _arguments(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def validate(rows, *, generated=False):
    """Проверка всей обязательной группы до отбора, включая незачётные варианты."""
    group = [r for r in rows if r["origin"] in (SOURCE, VARIANT)]
    seeds = [r for r in group if r["origin"] == SOURCE and r["agent"] == "planner"]
    if len(seeds) != 1:
        raise ValueError("train_profile: нужен один исходный план")
    seed, = seeds
    trace = seed.get("trace_id")
    step = plan_task(seed)
    if (not step or not isinstance(trace, str) or not trace.strip() or seed.get("parent") or seed["source"] != "collect"
            or type(seed.get("call_id")) is not int):
        raise ValueError("train_profile: ошибочная цель " + seed["id"])
    query = seed["messages"][1]["content"]
    context = f"Вопрос клиента: {query}\nЗадача: {step}"
    ids = {seed["call_id"]}
    variants = tools = 0
    for r in rows:
        if r["origin"] not in (SOURCE, VARIANT):
            if r.get("trace_id") == trace or r.get("parent") == seed["id"]:
                raise ValueError("train_profile: подмена источника " + r["id"])
            continue
        if (r.get("trace_id") != trace or r["user"] != seed["user"] or r["class"] != "refuse"):
            raise ValueError("train_profile: чужая траектория " + r["id"])
        if r is seed:
            continue
        messages = r["messages"]
        if r["origin"] == VARIANT:
            if (r["source"] != "generate" or r.get("parent") != seed["id"]
                    or r.get("call_id") != seed["call_id"] or not plan_task(r)
                    or messages[-1] != seed["messages"][-1] or messages[0] != seed["messages"][0]
                    or _text(messages[1]["content"]) == _text(query)):
                raise ValueError("train_profile: подмена парафразы " + r["id"])
            variants += 1
            continue
        if (r["source"] != "collect" or r["agent"] != "tickets" or r.get("parent")
                or type(r.get("call_id")) is not int or r["call_id"] in ids
                or len(messages) != 3 or messages[1] != {"role": "user", "content": context}):
            raise ValueError("train_profile: неверный контекст " + r["id"])
        ids.add(r["call_id"])
        calls = messages[-1].get("tool_calls", [])
        if (len(calls) != 1 or calls[0]["function"]["name"] != "create_ticket"
                or not _ticket_content(_arguments(calls[0]["function"]["arguments"]))):
            raise ValueError("train_profile: неверное обращение " + r["id"])
        tools += 1
    if tools != 1 or (generated and not variants):
        raise ValueError("train_profile: неполная группа " + seed["id"])


def training_turn(captured, ticket):
    """Сверяем продолжение после вызова с инструментом и фактическим тикетом."""
    targets = [r for r in captured if r["agent"] != "tickets" or r["messages"][-1].get("tool_calls")]
    validate(targets)
    worker = next(r for r in targets if r["agent"] == "tickets")
    call, = worker["messages"][-1]["tool_calls"]
    if not ticket or _arguments(call["function"]["arguments"]) != {
            "subject": ticket["subject"], "note": ticket["note"]}:
        raise ValueError("train_profile: расхождение с тикетом " + worker["id"])
    for r in captured:
        if r in targets:
            continue
        history = r["messages"][:-1]
        if (len(history) != 4 or history[:-1] != worker["messages"]
                or history[-1].get("tool_call_id") != call["id"]
                or _arguments(history[-1]["content"]) != {"ticket_id": ticket["id"], "status": "open"}):
            raise ValueError("train_profile: расхождение с захватом " + r["id"])
    return targets


def live(row, events, calls, ticket):
    if not plan_task(row) or not ticket or not _ticket_content(
            {"subject": ticket.get("subject"), "note": ticket.get("note")}):
        return False
    plan, reply = events
    agents = plan.get("agents", [])
    if (not isinstance(ticket.get("id"), str) or ticket.get("status") != "open"
            or reply.get("text") != f"Обращение оператору создано. Номер тикета — {ticket['id']}."
            or plan.get("question") is not None or plan.get("dropped") or len(agents) != 1
            or not agents[0].startswith("tickets: ")
            or not _live_task(agents[0].removeprefix("tickets: "), row["messages"][1]["content"])):
        return False
    if reply.get("handoff_path") == "reserve":
        return (not calls and ticket["subject"] == "Обращение к оператору"
                and ticket["note"] == row["messages"][1]["content"])
    return (reply.get("handoff_path") == "agent" and len(calls) == 1
            and calls[0]["tool"] == "create_ticket" and _arguments(calls[0].get("args"))
            == {"subject": ticket["subject"], "note": ticket["note"]})
