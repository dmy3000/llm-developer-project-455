"""Ответ по условиям карты для одиночного справочного шага плана."""
import json
import re

from kb import snapshot, terms


def reference_request(message):
    """Ответы о правилах банка без получения личных данных и подготовки действий."""
    text = " ".join(message.casefold().split())
    source = None
    if "ретро" in text and "перевыпус" in text and "карт" in text:
        source = "card_retro_archive"
    elif re.fullmatch(r"как (?:мне |можно |я могу )?заблокировать (?:мою |свою )?карт(?:у|очку)"
                      r"(?: (?:через чат|в чате))?[?.!]*", text):
        source = "block_card_rules"
    elif (re.match(r"(?:какие|каковы|что|как)\b", text) and "карт" in text
          and "блокировк" in text and re.search(r"последств|после|происход|влеч", text)
          and not re.search(r"разблок|перевыпус|мошен|лимит", text)):
        source = "block_card_rules"
    elif (re.match(r"(?:как|где|каким образом|что нужно|какие шаги)\b", text)
          and re.search(r"контактн\w* данн|контакт[ыаов]+", text)
          and re.search(r"обнов|измен|поменя|смен", text)
          and not re.search(r"\d|@|\b(?:мои|мой|покажи|обнови|измени|поменяй)\b", text)):
        source = "faq_contacts"
    if source:
        article = next((a for a in snapshot.read_articles() if a["source"] == source), None)
        return terms.CardTerms(article)
    return terms.resolve(message)


async def answer(message: str, tools: list, *, request: terms.CardTerms | None = None) -> dict | None:
    search = next((t for t in tools if t.name == "search_kb"), None)
    # Обычный вопрос о дебетовой карте остаётся в исходном плане.
    # Если выбран поиск, сохраняем название и не перефразируем запрос.
    request = request or terms.resolve(message, include_debit_terms=search is not None)
    if request is None:
        return None
    article = request.article
    if not article:
        return {"report": "Уточните, условия какой карты вас интересуют.", "tools": []}
    if not search:
        return {"report": "Нет доступа к базе знаний.", "tools": []}

    # Тот же инструмент агента с проверками доступа и журналированием.
    args = {"query": message, "limit": 2}
    result = json.loads(await search.on_invoke_tool(None, json.dumps(args, ensure_ascii=False)))
    valid = isinstance(result, dict) and "error" not in result and result.get("ok") is not False
    hits = result.get("results") if valid else None
    if not isinstance(hits, list):
        return {"report": "Не удалось проверить условия карты.", "tools": []}
    # Цитируем только совпавший с каталогом материал. Соседние статьи
    # не передаём редактору и не подписываем как источник этого ответа.
    match = next((hit for hit in hits if isinstance(hit, dict)
                  and hit.get("source") == article["source"]
                  and hit.get("title") == article["title"]
                  and hit.get("text") == article["body"]), None)
    if match is None:
        return {"report": "Не удалось найти подтверждённые условия этой карты.", "tools": []}
    call = {"tool": "search_kb", "args": args, "result": {"results": [match]}}
    text = match["text"]
    if match["source"] == "card_retro_archive":
        # Для перевыпуска показываем только проверенные условия до служебного блока.
        text = text.partition("===")[0].strip()
        match = dict(match, text=text)
        call["result"]["results"] = [match]
    if request.debit_grace and not terms.GRACE.search(text.casefold()):
        text = "В условиях этой карты льготный период не указан."
    report = f'{match["title"]}\n{text}\nИсточник: {match["source"]}'
    return {"report": report, "tools": [call]}
