"""Расширение разговорных запросов банковскими терминами для Nomic."""
import re

from kb import build_snapshot as builder, snapshot, terms


def concept(query: str) -> str | None:
    text = query.casefold().replace("ё", "е")
    if request := terms.resolve(text):
        if request.debit_grace:
            return request.article["title"]
        return "кредитная карта льготный период" if request.article else None
    if re.search(r"беспроцентн|без\s+(?:начисления\s+)?процент|грейс", text):
        if not re.search(r"вклад|депозит|рассрочк|ипотек|дебетов", text):
            return "кредитная карта льготный период"
    if re.search(r"перевод|перевес|отправ|перечисл", text):
        if re.search(r"сутк|дневн|за день|в день|ежеднев", text):
            return "дневной лимит переводов другим людям"
        if re.search(r"месячн|за месяц|в месяц", text) and re.search(r"лимит|предел|ограничен", text):
            return "лимиты переводов дневной месячный"
    return None


def embed_query(query: str) -> list[float]:
    label = concept(query) if builder.EMBED_MODEL == snapshot.NOMIC else None
    texts = [query, label] if label else [query]
    vectors = builder.embed([builder.QUERY_PREFIX + text for text in texts], timeout=5)
    if not label:
        return vectors[0]
    # Косинусное расстояние не зависит от масштаба. Сохраняем исходную формулировку.
    vector = [x + 2 * y for x, y in zip(*vectors, strict=True)]
    snapshot.validate_vector(vector)
    return vector
