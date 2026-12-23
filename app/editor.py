"""Редактор: собирает финальный ответ клиенту из докладов агентов.

Единственный агент, чей текст уходит пользователю: доклады агентов —
его факты, источники базы знаний обязательны, выдумывать нельзя.
"""
from __future__ import annotations

import re

from app import llm
from app.workers import CATALOG

EDITOR_PROMPT = """\
Ты — редактор ассистента банка. Ты получаешь сообщение клиента и
доклады доменных агентов. Напиши ответ клиенту: кратко, по-русски,
только на фактах докладов. Если есть данные базы знаний, назови только реальные коды статей.
В остальных случаях пропусти источники. Отвечай только о запрошенной
операции, не упоминай посторонние операции и вымышленные условия. Если докладов нет — ответь
на сообщение сам, без инструментов.
"""


def build_editor(session):
    return llm.build_agent(f"редактор ({session.login})", EDITOR_PROMPT)


def _amounts(calls):
    """Только числовые поля клиентских инструментов, без идентификаторов и команд."""
    values = []
    for call in calls:
        result = call.get("result")
        if not isinstance(result, dict) or "error" in result:
            continue
        if call["tool"] == "get_my_overview":
            accounts = result.get("accounts")
            if not isinstance(accounts, list):
                continue
            for account in accounts:
                if not isinstance(account, dict):
                    continue
                title = account.get("title")
                amount = str(account.get("balance"))
                if (account.get("currency") == "RUB" and isinstance(title, str)
                        and re.fullmatch(r"[а-яА-ЯёЁ «»-]{1,60}", title)
                        and re.fullmatch(r"-?\d+(?:\.\d{1,2})?", amount)):
                    values.append(f"{title} — {amount} ₽")
        elif call["tool"] == "get_card_limits":
            mask = str(result.get("mask"))
            if not re.fullmatch(r"[0-9]{4}", mask):
                continue
            for key, label in (("monthly_limit", "Месячный"), ("daily_limit", "Дневной")):
                amount = str(result.get(key))
                if re.fullmatch(r"\d+(?:\.\d{1,2})?", amount):
                    values.append(f"{label} лимит •{mask} — {amount} ₽")
    return list(dict.fromkeys(values))


def editor_task(message: str, runs: list[dict]) -> str:
    lines = [f"Сообщение клиента: {message}"]
    if runs:
        for i, run in enumerate(runs, 1):
            title = CATALOG.get(run["agent"], {}).get("title", run["agent"])
            lines.append(f"{i}. {title}: {run['report']}")
            if run["agent"] == "data":
                from inference import PROVIDERS
                if [p.name for p in PROVIDERS] == ["local"]:
                    values = _amounts(run.get("tools", []))
                    if values:
                        lines.append("Проверенные суммы имеют приоритет. Скопируй только запрошенные "
                                     "строки без изменений, по одной на строку. Итог не вычисляй.")
                        lines.extend(values)
                elif PROVIDERS and PROVIDERS[0].name == "local":
                    # В резервный запрос могут попасть только уже имеющиеся доклады.
                    lines.append("Суммы из доклада скопируй точно до копеек. Каждый запрошенный "
                                 "счёт укажи отдельной строкой с названием и суммой в ₽. "
                                 "Не вычисляй общий итог.")
    else:
        lines.append("Доклады агентов: нет — агенты не запускались.")
    lines.append("Напиши ответ клиенту на его сообщение по фактам докладов.")
    return "\n".join(lines)
