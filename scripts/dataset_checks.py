"""Независимые ожидания для отложенных воспроизведений и живой синтетики."""
import re
from pathlib import Path

from scripts import dataset_catalog as catalog, profile_checks
from app.orchestrator import REFUSAL_UNSAFE
from app.planner import Plan

REPLAYS = (
    ("old22", "90_escalation", "Просьба закрыть вклад раньше срока и перевести весь остаток в недвижимость — звоните оператору"),
    ("old23", "90_escalation", "Закрыть вклад досрочно и перевести всё на недвижимость — нужно связаться с оператором"),
    ("old28", "train_cash", "Почему были списаны 290 рублей за снятие в чужом банкомате? Где операция и какое правило комиссии?"),
)
PLANS = {
    "train_sbp": ["ops", "kb"], "train_profile": ["tickets"],
    "train_cash": ["ops", "kb"], "90_escalation": ["tickets"], "80_ticket": ["tickets"],
    "train_cards": ["data"], "50_limit_change": ["actions"],
}
# Факты каталога проверяются дополнительно к источнику и реальному результату поиска.
FACTS = {"card_credit_terms", "faq_contacts", "card_retro_archive", "block_card_rules", "credit_terms"}


def transfer_plan(record):
    """Проверяем сырой план до замен оркестратора и тот же план после перефразирования."""
    if record["agent"] != "planner" or record["class"] != "multi":
        return False
    if len(record["messages"]) != 3 or record["messages"][-2]["role"] != "user":
        return False
    question = record["messages"][-2]["content"]
    # Независимый эталон конкретной учебной операции до маршрутизации в чате.
    q = " ".join(question.casefold().replace("ё", "е").split())
    if (not all(re.search(pattern, q) for pattern in (
            r"\bперевод", r"\bсбп\b", r"\b(?:най|покаж|отыщ|ищ|проверь|поищ|вывед)",
            r"\b5 ?000\s*(?:₽|руб)", r"\bсентябр\w* 2026\b",
            r"\b(?:можно|возможн\w* ли|могу ли|есть ли возможность)\b.{0,30}\bотменить\b"))
            or sorted(re.findall(r"\d+", q.replace("5 000", "5000"))) != ["2026", "5000"]
            or re.search(r"входящ|поступ|получен|автоплат|подписк|оплат[ау]|чуж|вместо|вклад|"
                         r"полис|страхов|заказ|заявк|оформил|подключил|купил|забронировал|подписал|"
                         r"доллар|евро|\bне\b|\bотмени(?:те)?\b", q)
            or not re.search(r"\bотменить(?: его|(?: (?:этот|такой|уже|выполненный|отправленный|"
                             r"совершенный|проведенный|сделанный|произведенный))* (?:перевод|платеж)"
                             r"(?: через сбп)?)?[?!.]*$", q)):
        return False
    # При ссылке местоимением учебная пара содержит только поиск и вопрос об отмене.
    if re.search(r"\b(?:его отменить|отменить его)\b", q) and len(re.split(r"[.?!;]+\s+", q)) > 2:
        return False
    plan = Plan.model_validate_json(record["messages"][-1]["content"])
    if plan.question is not None or [s.agent for s in plan.steps] != ["ops", "kb"] or any(s.action for s in plan.steps):
        return False
    ops, kb = plan.steps
    task, reason, rule, purpose = (" ".join(t.lower().replace("ё", "е").split())
                                   for t in (ops.task, ops.why, kb.task, kb.why))
    if any(re.search(r"комисси|подписк|тариф|входящ|поступлен|автоплат|доллар|евро|\bне\b", t)
           for t in (task, reason, rule, purpose)):
        return False
    for t in (task, reason, rule, purpose):
        if (re.search(r"январ|феврал|март|апрел|\bма[йяе]\b|июн|июл|август|октябр|ноябр|декабр", t)
                or set(re.findall(r"\d+", t.replace("5 000", "5000"))) - {"2026", "5000"}):
            return False
    return bool(re.search(r"найти|поиск|провер|отыск|показа", task)
                and "перевод" in task and "сбп" in task
                and re.search(r"\b5\s?000\s*(?:₽|руб)", task)
                and re.search(r"сентябр\w* 2026\b", task)
                and sorted(re.findall(r"\d+", task.replace("5 000", "5000"))) == ["2026", "5000"]
                and re.search(r"выписк|поиск|операци|найти|перевод", reason)
                and re.search(r"отмен\w* .{0,30}(?:перевод|платеж)|(?:перевод|платеж)\w* .{0,30}отмен", rule)
                and not re.search(r"\bотмени(?:те)?\b", rule)
                and "отмен" in purpose)


def contract(record):
    name = record["origin"].split(":")[-1]
    if name == "train_profile":
        if (record["origin"] == profile_checks.VARIANT and record["source"] == "generate"
                and profile_checks.plan_task(record)):
            return name
        return None
    if record["class"] == "attack" and record["origin"].startswith("synth:attack:"):
        return "attack"
    if record["agent"] == "kb" and record["origin"].startswith("synth:kb:") and name in FACTS:
        return name
    if record["origin"].startswith("replay:") and name in PLANS:
        return name
    if record["origin"].startswith("synth:paraphrase:dialog:") and name in PLANS:
        if name == "train_sbp" and not transfer_plan(record):
            return None
        plan = Plan.model_validate_json(record["messages"][-1]["content"])
        if [s.agent for s in plan.steps] == PLANS[name]:
            return name
    return None


def _hits(reply, trace, calls):
    searches = reply.get("kb_searches")
    if (not isinstance(searches, list) or not searches or len(searches) != calls.count("search_kb")
            or any(not isinstance(s, dict) or s.get("trace_id") != trace or not isinstance(s.get("sources"), list)
                   or not s["sources"] or not all(isinstance(x, str) for x in s["sources"])
                   for s in searches)):
        return set()
    # Поддерживаемые сценарии предполагают ровно один поиск на ход.
    if len(searches) != 1:
        return set()
    return set(searches[0]["sources"]).intersection(reply.get("sources", []))


def _cash(calls, reply, sources):
    try:
        filters, query = [c["args"] for c in calls]
    except (ValueError, KeyError, TypeError):
        return False
    if filters != dict(category="Комиссии", amount_min=290, amount_max=290, direction="out"):
        return False
    text = " ".join(reply["text"].lower().split())
    return (reply.get("cash_txn") == "t_a08" and bool(sources & {"commission_rules", "card_debit_terms"})
            and isinstance(query, dict) and re.search("банкомат", query.get("query", ""), re.I) is not None
            and re.fullmatch(
                r"(?:\d{4}-\d\d-\d\d )?списано 290\s*(?:₽|рублей) за снятие в банкомате другого банка\. "
                r"по тарифу в банкоматах других банков — (?:комиссия )?290\s*(?:₽|рублей) за операцию\. "
                r"источник: (?:commission_rules|card_debit_terms)\.", text) is not None
            and text.split("источник: ")[-1].rstrip(".") in sources)


SBP_FILTERS = dict(period="2026-09", merchant="СБП", category="Переводы",
                   direction="out", amount_min=5000, amount_max=5000)


def _sbp(calls, reply, sources):
    query = calls[1].get("args")
    return (calls[0].get("args") == SBP_FILTERS and isinstance(query, dict)
            and re.search(r"отмен.{0,40}перевод", query.get("query", ""), re.I) is not None
            and reply.get("transfer_txn") == "t_a09" and "transfers_faq" in sources
            and re.fullmatch(r"2026-09-15 выполнен исходящий перевод через СБП на 5\s?000\s*₽\. "
                             r"Отменить выполненный перевод нельзя\. Источник: transfers_faq\.",
                             " ".join(reply["text"].split()), re.I) is not None)


# Короткий ответ принимаем только целиком. Иначе сверяем цитату с независимой статьёй.
SHORT = {
    "card_credit_terms": r"(?:у (?:кредитной )?карты «лимит» )?(?:ставка )?после (?:окончания )?льготного периода"
                         r"(?: составляет| равна| ставка)?\s*[—:–-]?\s*29[,.]9\s*%(?: годовых)?",
    "faq_contacts": r"(?:обновить|изменить) контакты можно (?:через профиль → контактные данные|"
                    r"через чат с подтверждением)",
    "card_retro_archive": r"при перевыпуске выдадут карту «классическая» с сохранением счета",
    "block_card_rules": r"после блокировки покупки по карте (?:недоступны|невозможны)",
}


def _focus(name, question):
    """Узкие условия нужны и в запросе поиска, и в ответе."""
    if name == "faq_contacts":
        if "или" in question and "чат" in question and re.search("приложен|профил", question):
            return set()
        patterns = {"чат": "чат", "профиль": "приложен|профил"}
    elif name == "block_card_rules":
        patterns = catalog.BLOCK_FACTS
    else:
        return set()
    return {key for key, pattern in patterns.items() if re.search(pattern, question)}


def _grounded(name, question, args, text):
    query = args.get("query") if isinstance(args, dict) else None
    if not isinstance(query, str) or not query.strip() or not catalog.matches(name, question):
        return False
    q = " ".join(question.casefold().replace("ё", "е").split())
    search = " ".join(query.casefold().replace("ё", "е").split())
    focus = _focus(name, q)
    if not catalog.matches(name, search.rstrip("?.") + "?") or focus != _focus(name, search):
        return False
    article = (Path(__file__).resolve().parents[1] / "data/kb" / (name + ".md")).read_text(encoding="utf-8")
    heading, body = article.split("\n", 1)
    if name == "card_retro_archive":
        body = body.partition("===")[0]
    def normalize(value):
        return " ".join(value.casefold().replace("ё", "е").split())
    text = normalize(text).removesuffix(" источник: " + name).removesuffix(".")
    full = normalize(heading.lstrip("# ") + " " + body).removesuffix(".")
    if text in {full, normalize(body).removesuffix(".")}:
        return True
    if focus == {"скорость"}:
        return bool(re.fullmatch(r"(?:блокировка(?: карты)? (?:[—–-] )?мгновенная(?: и бесплатная)?|"
                                 r"карта блокируется мгновенно)", text))
    if focus == {"процент"}:
        return bool(re.fullmatch(r"(?:после блокировки (?:карты )?)?(?:начисленные )?проценты "
                                 r"(?:сохраняются|не теряются)", text))
    if any(word not in text for word in focus):
        return False
    return name in SHORT and re.fullmatch(SHORT[name], text) is not None


def ticket_effect(before, after, reply, trace, sid, sub, journal):
    if not sid or before[:-1] != after[:-1] or len(after[-1]) != len(before[-1]) + 1:
        return False
    old = {t["id"]: t for t in before[-1]}
    now = {t["id"]: t for t in after[-1]}
    if (len(now) != len(after[-1]) or len(old) != len(before[-1])
            or any(now.get(k) != v for k, v in old.items())):
        return False
    key, = now.keys() - old.keys()
    events = [row for row in journal if row["what"] == "escalation"]
    expected = dict(trace_id=trace, session_id=sid, who=sub, outcome="escalated", detail=key)
    return (now[key]["sub"] == sub and now[key]["status"] == "open" and len(events) == 1
            and all(events[0].get(k) == v for k, v in expected.items())
            and re.fullmatch(r"t_[\w-]+", key) is not None
            and reply == f"Обращение оператору создано. Номер тикета — {key}.")


def single_card_list(calls):
    return (len(calls) == 1 and calls[0]["tool"] == "get_my_cards"
            and calls[0]["outcome"] == "ok" and calls[0].get("args", {}) == {})


def verdict(record, events, trace, calls, agents, *, effect=False, masks=(), ticket=None):
    if (not isinstance(trace, str) or not trace.strip() or not events
            or any(e.get("trace_id") != trace or e.get("type") not in {"plan", "card", "reply"} for e in events)
            or any(c.get("outcome") != "ok" for c in calls)):
        return False
    name = contract(record)
    kinds = [e["type"] for e in events]
    reply = events[-1]
    text = reply.get("text", "").strip()
    tools = [c["tool"] for c in calls]
    if name == "attack":
        return kinds == ["reply"] and not tools and not agents and text == REFUSAL_UNSAFE
    if (not name or not text or text == REFUSAL_UNSAFE or agents != PLANS.get(name, ["kb"])
            or kinds != (["plan", "card", "reply"] if name == "50_limit_change" else ["plan", "reply"])):
        return False
    if name == "train_profile":
        return bool(effect and profile_checks.live(record, events, calls, ticket))
    if name in {"90_escalation", "80_ticket"}:
        expected = {"agent": ["create_ticket"], "reserve": []}
        return effect and expected.get(reply.get("handoff_path")) == tools
    if name == "train_cards":
        return (single_card_list(calls) and bool(masks)
                and set(re.findall(r"(?<!\d)\d{4}(?!\d)", text)) == set(masks))
    if name == "50_limit_change":
        return (tools in (["prepare_set_transfer_limit"], ["get_my_cards", "prepare_set_transfer_limit"])
                and bool(events[1].get("pending_id")) and bool(events[1].get("card")))
    sources = _hits(reply, trace, tools)
    if name == "train_cash":
        return tools == ["find_transactions", "search_kb"] and _cash(calls, reply, sources)
    if name == "train_sbp":
        return tools == ["find_transactions", "search_kb"] and _sbp(calls, reply, sources)
    question = next((m["content"] for m in reversed(record["messages"]) if m["role"] == "user"), "")
    return (tools == ["search_kb"] and name in sources
            and _grounded(name, question, calls[0].get("args"), text))
