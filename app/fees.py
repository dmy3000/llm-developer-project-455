"""Сверка списания за обслуживание с выпиской и тарифом по данным MCP."""
from __future__ import annotations

import json
import re


async def service_fee(message: str, runs: list[dict], tools: list) -> str | None:
    """Для одного указанного списания используем только проверяемые факты."""
    question = message.lower()
    if "обслуживан" not in question or not re.search(r"спис|снял|комисси", question):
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
    if periods and (period := periods.pop()):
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
    return fact + " " + matched[0]["product"] + ". Условия тарифа — " + matched[0]["description"] + "."
