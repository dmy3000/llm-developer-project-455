"""Совместная сверка выполненного перевода СБП и правила его отмены."""
import json
import re
from datetime import date

_MONTHS = "январ феврал март апрел ма июн июл август сентябр октябр ноябр декабр".split()


def ambiguous_cancel(text):
    """Не связываем местоимение с переводом, если в тексте есть другой объект."""
    t = " ".join(text.casefold().replace("ё", "е").split())
    if not (re.search(r"\bсбп\b", t) and re.search(r"\bперевод", t) and re.search(r"\bотмен", t)):
        return False
    if re.search(r"\bотменить (?:(?:этот|такой|уже|выполненный|отправленный) )*перевод\b[.?!]*$", t):
        return False
    # Если действие меняется, у «его» больше нет однозначной привязки.
    return bool(re.search(r"\b(?:автоплатеж|подписк|платн\w* услуг|оплат[ау]|заказ|заявк|полис|страховк|"
                          r"оформил|подключил|купил|забронировал|подписал|заказал)", t))


def inquiry(text):
    """Только поиск исходящего перевода и информационный вопрос об отмене."""
    t = " ".join(text.casefold().replace("ё", "е").split())
    if (ambiguous_cancel(t) or not all(re.search(part, t) for part in (
            r"\bсбп\b", r"\bперевод", r"\b(?:най|покаж|отыщ|ищ|проверь|поищ|вывед)",
            r"\b(?:можно ли|возможн\w* ли|могу ли|можно его|возможно ли|есть ли возможность)",
            r"\bотмен(?:ить|а|ы|у)\b"))
            or re.search(r"\b(?:входящ|поступ|получен|отмени(?:те)?\b|не\b|вместо|вклад|чуж|доллар|евро)", t)):
        return None
    # Отмена должна относиться к переводу, а не к другому вопросу в той же реплике.
    if not re.search(r"\b(?:можно ли|возможн\w* ли|могу ли|можно|есть ли возможность)"
                     r"(?: (?:его|этот перевод|этот платеж))? отменить"
                     r"(?: (?:его|(?:(?:этот|такой|уже|выполненный|отправленный|произведенный|"
                     r"совершенный|проведенный|сделанный) )*(?:перевод|платеж)(?: через сбп)?))?"
                     r"[.?!]*$", t):
        return None
    t = re.sub(r"(?<=\d) (?=\d{3}\b)", "", t)
    money = re.findall(r"(?<![\d.,+-])\b(\d{1,10})\s*(?:₽|руб\w*|р\.)", t)
    months = re.findall(r"\b(" + "|".join(_MONTHS) + r")(?:ь|я|а|е|й)?\b", t)
    years = re.findall(r"\b(20\d{2})\b(?!\s*(?:₽|руб|р\.))", t)
    if (len(money) != 1 or len(months) != 1 or len(years) > 1 or int(money[0]) <= 0
            or len(re.findall(r"\d+", t)) != 1 + len(years)):
        return None
    year = years[0] if years else date.today().year
    return dict(period=f"{year}-{_MONTHS.index(months[0])+1:02d}", merchant="СБП",
                category="Переводы", direction="out", amount_min=int(money[0]), amount_max=int(money[0]))


async def read(agent, tools, filters):
    name, args = (("find_transactions", filters) if agent == "ops" else
                  ("search_kb", dict(query="Переводы: как это работает. Можно ли отменить перевод через СБП?", limit=2)))
    tool = next((t for t in tools if t.name == name), None)
    if not tool:
        return {"report": "Нет доступа", "tools": []}
    result = json.loads(await tool.on_invoke_tool(None, json.dumps(args, ensure_ascii=False)))
    return {"report": "", "tools": [dict(tool=name, args=args, result=result)]}


def reply(runs, filters, sub):
    failed = "Не удалось однозначно сверить перевод и правило отмены. Уточните данные.", None
    if len(runs) != 2 or any(len(run["tools"]) != 1 for run in runs):
        return failed
    ops, kb = [run["tools"][0]["result"] for run in runs]
    if (any("error" in data or data.get("ok") is False for data in (ops, kb))
            or ops.get("client_id") != sub or len(ops.get("transactions", [])) != 1):
        return failed
    txn = ops["transactions"][0]
    if (not txn.get("txn_id") or txn.get("status") != "completed"
            or any(txn.get(k) != filters[k] for k in ("category", "merchant", "direction"))
            or txn.get("amount") != filters["amount_min"]
            or not txn.get("ts", "").startswith(filters["period"] + "-")
            or not any(hit.get("source") == "transfers_faq" and
                       "отменить перевод нельзя" in " ".join(hit.get("text", "").lower().split())
                       for hit in kb.get("results", []))):
        return failed
    return (f'{txn["ts"][:10]} выполнен исходящий перевод через СБП на {filters["amount_min"]} ₽. '
            'Отменить выполненный перевод нельзя. Источник: transfers_faq.', txn["txn_id"])
