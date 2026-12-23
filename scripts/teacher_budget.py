"""Общий лимит сборок под блокировкой dataset_store.locked, в нанодолларах."""
import hashlib
import json
import os
from decimal import Decimal, ROUND_CEILING
from pathlib import Path

from scripts import dataset_store as store

URL = "https://openrouter.ai/api/v1"
MODEL = "deepseek/deepseek-v3.2"
ROUTE = "deepinfra/fp4"
LIMIT = 100_000_000
# Резервируем даже полный контекст маршрута плюс выход, без оценки токенизатором.
WINDOW = 163840
OUTPUT = 900
RESERVE = WINDOW * 260 + OUTPUT * 380
PROVIDER = {"only": [ROUTE], "allow_fallbacks": False,
            "max_price": {"prompt": 0.26, "completion": 0.38, "request": 0}}


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def validate_route(endpoints):
    match, = [e for e in endpoints if e.get("tag") == ROUTE]
    prices = match["pricing"]
    rates = {"prompt": "0.00000026", "completion": "0.00000038",
             "input_cache_read": "0.00000026"}
    if (not 0 < match["context_length"] <= WINDOW or not {"prompt", "completion"} <= prices.keys()
            or any(not 0 <= Decimal(str(v)) <= Decimal(rates.get(k, "0"))
                   for k, v in prices.items() if k != "discount")):
        raise ValueError("Цена или окно учителя вне лимита")


def spent(work: Path):
    """Все попытки, включая отклонённые ответы и незавершённые сборки."""
    paid, ids = 0, set()
    for path in work.glob("teacher-*.json"):
        ledger = json.loads(path.read_text())
        if (ledger["model"] != MODEL or ledger["route"] != ROUTE
                or not isinstance(ledger["calls"], list)):
            raise ValueError("Повреждён журнал учителя")
        for row in ledger["calls"]:
            amount, request = row.get("paid"), row.get("request_id")
            if (type(amount) is not int or not 0 < amount <= RESERVE
                    or not isinstance(request, str) or not request or request in ids):
                raise ValueError("Незакрытый резерв или некорректная квитанция")
            paid += amount
            ids.add(request)
    return paid, ids


def start(work: Path, build_id: str):
    # Создание с O_EXCL исключает повтор одного и того же платного цикла.
    name = os.environ.get("DATASET_BUDGET_ID", "")
    if not name.isalnum() or len(name) > 64:
        raise ValueError("Задайте уникальный DATASET_BUDGET_ID для платной сборки")
    path = work / ("teacher-" + name + ".json")
    previous, _ = spent(work)
    if previous + RESERVE > LIMIT:
        raise ValueError("Исчерпан общий лимит учителя")
    with path.open("x") as f:
        json.dump({"build_id": build_id, "model": MODEL, "route": ROUTE,
                   "previous_paid": previous, "calls": []}, f)
    return path


def reserve(path, messages):
    data = json.loads(path.read_text())
    rows = data["calls"]
    total, _ = spent(path.parent)
    if (len(rows) >= 51 or total + RESERVE > LIMIT
            or total != data["previous_paid"] + sum(r["paid"] for r in rows)):
        raise ValueError("Лимит учителя или незакрытый резерв")
    kind = "kb" if messages[0]["content"].startswith("KB-QA") else (
        "variants" if messages[1]["content"].startswith("{") else "attack")
    row = dict(attempt=len(rows)+1, task=kind, reserved=RESERVE,
               prompt_sha256=digest(json.dumps(messages, ensure_ascii=False)))
    if kind == "kb" and messages[1]["content"].startswith("{"):
        row["article"] = json.loads(messages[1]["content"])["source"]
    rows.append(row)
    store.write_json(path, data)


def settle(path, answer):
    data = json.loads(path.read_text())
    row = data["calls"][-1]
    usage = answer["usage"]
    inp, out = usage["prompt_tokens"], usage["completion_tokens"]
    cost = usage["cost"]
    if (type(cost) not in (int, float) or not 0 < cost <= RESERVE / 1e9
            or type(inp) is not int or type(out) is not int
            or not 0 < inp <= WINDOW or not 0 < out <= OUTPUT
            or answer["model"] != MODEL or answer["provider"].lower() != "deepinfra"
            or not isinstance(answer.get("id"), str) or not answer["id"] or "paid" in row
            or any(r.get("request_id") == answer["id"] for p in path.parent.glob("teacher-*.json")
                   for r in json.loads(p.read_text())["calls"])):
        raise ValueError("Нельзя подтвердить расход или маршрут")
    amount = int((Decimal(str(cost))*10**9).to_integral_value(rounding=ROUND_CEILING))
    text = answer["choices"][0]["message"]["content"]
    row.update(paid=amount, request_id=answer["id"], input_tokens=inp, output_tokens=out,
               response_sha256=digest(text or ""))
    store.write_json(path, data)
    return answer["id"]


def verdict(path, request, reason):
    if path is None:
        return
    data = json.loads(path.read_text())
    row = data["calls"][-1]
    if row["request_id"] != request:
        raise ValueError("Ответ не соответствует квитанции")
    row["verdict"] = reason
    store.write_json(path, data)
