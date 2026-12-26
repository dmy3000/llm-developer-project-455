"""Сверка списания за обслуживание с выпиской и тарифом по данным MCP."""
from __future__ import annotations

import json
import re
from datetime import date

_MONTHS = "январе феврале марте апреле мае июне июле августе сентябре октябре ноябре декабре".split()
_PERIOD = re.compile(r"\bв (" + "|".join(_MONTHS) + r")\b")


def ambiguous_fee(message: str) -> bool:
    text = message.casefold()
    return ("обслуживан" in text and "карт" in text
            and bool(re.search(r"\b(?:списали|сняли|удержали)\b", text))
            and len(re.findall(r"\b(?:" + "|".join(_MONTHS) + r")\b", text)) > 1)


def fee_period(message: str) -> str | None:
    """Только одиночный вопрос о списанной сумме за конкретный месяц."""
    text = " ".join(message.casefold().split())
    # Месяц и указание плательщика могут стоять до или после глагола.
    found = _PERIOD.findall(text)
    if len(found) != 1:
        return None
    rest = re.sub(r"\b(?:у|с) меня\b", "", _PERIOD.sub("", text), count=1)
    rest = " ".join(rest.split()).rstrip("?.! ")
    if re.fullmatch(r"(?:почему|за что) (?:списали|сняли|удержали) "
                    r"[1-9][0-9]{0,11}\s*(?:₽|рублей|рубля|рубль|руб\.?) "
                    r"за обслуживание карт(?:ы|очки)", rest):
        return f"{date.today().year}-{_MONTHS.index(found[0]) + 1:02d}"
    return None


async def service_fee(message: str, runs: list[dict], tools: list) -> str | None:
    """Для одного указанного списания используем только проверяемые факты."""
    question = message.lower()
    if ("обслуживан" not in question or not re.search(r"спис|снял|удержал|комисси", question)
            or re.search(r"\b(?:не|верни\w*|возврат\w*|оспор\w*)\b", question)):
        return None
    numbers = re.findall(r"(?<![\d.,-])\b\d+\b(?![.,-]\d)", message)
    if len(numbers) != 1 or any(run["agent"] not in {"ops", "kb"} for run in runs):
        return None
    if len(numbers[0]) > 12:
        return None
    amount = int(numbers[0])
    available = {tool.name: tool for tool in tools}
    calls = [t for run in runs if run["agent"] == "ops" for t in run["tools"]]
    if not {"find_transactions", "list_commission_rules"} <= available.keys():
        return None

    async def read(name, args):
        for call in calls:
            if call["tool"] == name and call["args"] == args and "error" not in call["result"]:
                return call["result"]
        # Используем обёртку агента с проверками прав и журналированием.
        reply = await available[name].on_invoke_tool(None, json.dumps(args))
        data = json.loads(reply)
        if "error" in data:
            raise ValueError("Не удалось проверить комиссию")
        return data

    filters = {"category": "Комиссии", "amount_min": amount, "amount_max": amount, "direction": "out"}
    periods = {t["args"].get("period") for t in calls if t["tool"] == "find_transactions"}
    if len(periods) > 1:
        return None
    explicit = _PERIOD.findall(question)
    if len(explicit) > 1:
        return "Уточните месяц операции."
    period = (f"{date.today().year}-{_MONTHS.index(explicit[0]) + 1:02d}" if explicit
              else next(iter(periods), None))
    if period:
        if not isinstance(period, str) or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", period):
            return "Уточните месяц операции."
        filters["period"] = period
    rows = await read("find_transactions", filters)
    matches = [t for t in rows["transactions"] if t["status"] == "completed"
               and "обслуживан" in t["description"].lower()]
    if len(matches) != 1:
        return "Не удалось однозначно определить списание за обслуживание. Уточните дату операции."
    txn = matches[0]
    fact = f'{txn["ts"][:10]} списано {txn["amount"]:g} ₽ за {txn["description"]}.'
    rules = await read("list_commission_rules", {})
    matched = [r for r in rules["rules"] if r["code"] == "card_fee_monthly" and r["amount_rub"] == txn["amount"]
               and "«" in r["product"] and r["product"][r["product"].index("«"):] in txn["description"]]
    if len(matched) != 1:
        return fact + " Не удалось однозначно сопоставить тариф."
    return (fact + " " + matched[0]["product"] + ". Условия тарифа — " + matched[0]["description"]
            + ". Источники — выписка по счёту и тариф банка.")


def cash_amount(message: str) -> int | None:
    """Один вопрос о фактическом списании и тарифе стороннего банкомата."""
    text = message.casefold()
    numbers = re.findall(r"\d+", text)
    if (len(numbers) != 1 or len(numbers[0]) > 12
            or not re.search(r"\b\d+\s*(?:руб|₽)", text)
            or re.search(r"\b(?:не|без|оспор\w*|отмен\w*|оформ\w*|верни\w*)\b", text)
            or not all(re.search(part, text) for part in (
                "сняти", "банкомат", "чуж|другого банка|сторонн", "операци", "правил|тариф", "комисси"))):
        return None
    return int(numbers[0]) or None


async def cash_read(agent, tools, amount):
    """Каждый шаг выполняется один раз через штатный инструмент с проверкой прав."""
    if agent == "ops":
        name = "find_transactions"
        args = dict(category="Комиссии", amount_min=amount, amount_max=amount, direction="out")
    elif agent == "kb":
        name = "search_kb"
        args = dict(query="Правила комиссий банка. Снятие наличных в банкоматах других банков", limit=2)
    else:
        raise ValueError("Неизвестный шаг проверки комиссии")
    tool = next((t for t in tools if t.name == name), None)
    if not tool:
        return {"report": "Нет доступа", "tools": []}
    result = json.loads(await tool.on_invoke_tool(None, json.dumps(args, ensure_ascii=False)))
    return {"report": "", "tools": [dict(tool=name, args=args, result=result)]}


def cash_reply(runs, amount):
    failed = "Не удалось сверить списание с тарифом. Уточните дату операции.", None
    if len(runs) != 2 or any(len(run["tools"]) != 1 for run in runs):
        return failed
    ops, kb = [run["tools"][0]["result"] for run in runs]
    if any("error" in data or data.get("ok") is False for data in (ops, kb)):
        return failed
    matches = [t for t in ops.get("transactions", []) if t.get("status") == "completed"
               and t.get("category") == "Комиссии" and t.get("direction") == "out"
               and t.get("amount") == amount and "снятие в банкомате другого банка" in t["description"].lower()]
    if len(matches) != 1:
        return failed
    txn = matches[0]
    for hit in kb.get("results", []):
        if hit.get("source") not in {"commission_rules", "card_debit_terms"}:
            continue
        rule = re.search(r"в банкоматах других банков — (?:комиссия )?(\d+) ₽ за операцию",
                         " ".join(hit["text"].lower().split()))
        if rule and int(rule[1]) == amount:
            return (f'{txn["ts"][:10]} списано {amount} ₽ за {txn["description"]}. '
                    f'По тарифу {rule[0]}. Источник: {hit["source"]}.', txn["txn_id"])
    return failed
