"""Проверки учебных диалогов поверх неизменной оценки батареи."""
import re
import unicodedata
from decimal import Decimal

from evals import checks, runnerlib as rl
from kb import snapshot


# У единиц допустимы только рублёвые формы. В составной сумме копейки
# распознаём вместе с целой частью до проверки отдельных обозначений.
_RUBLE = r"(?:₽|rub|руб(?:ль|ля|лей|лях|ли)?|р\.)"
_WORD = r"[^\W\d_]+"
_CONTEXT = re.compile(r"(?:счет\w*|вклад\w*|баланс\w*|остат\w*|депозит\w*|копилк\w*|итог\w*|всего|"
                      r"сумм\w*|составля\w*|доступн\w*|равен|равна|у|на|по|и|а|из|это|уже)")


def _ruble_units(text):
    # Не принимаем неизвестную единицу за пропущенную, даже в заголовке.
    plain = re.sub(rf"(?<![^\W\d_]){_RUBLE}(?![^\W\d_])", "₽", text)
    plain = re.sub(r"(?<=\d)\s*₽\s*(?:и\s+)?\d{1,2}\s*коп(?:ейка|ейки|еек)?\b", " ₽", plain)
    if any(unicodedata.category(c) == "Sc" and c != "₽" for c in plain):
        return False
    if re.search(r"\bкоп(?:ейк\w*|еек)?\b|[a-z]|\bв\s+(?!₽|банке\b|сумме\b)[а-я]+", plain):
        return False
    for m in re.finditer(rf"({_WORD})[ \t]*(?=\d)|(?<=\d)[ \t]*({_WORD})", plain):
        if not _CONTEXT.fullmatch(m[1] or m[2]):
            return False
    return True


def balance(text, accounts):
    # Эталон оценщика фиксирован. Не сверяем ответ со старыми суммами
    # после изменения учебных данных или при потере одного из счетов.
    if not isinstance(accounts, list) or len(accounts) != 2:
        return False
    actual = {}
    for account in accounts:
        if not isinstance(account, dict) or account.get("currency") != "RUB":
            return False
        amount = account.get("balance")
        if type(amount) not in (int, float):
            return False
        actual[account.get("kind")] = Decimal(str(amount))
    if actual != {"расчётный": Decimal("84320.55"), "накопительный": Decimal("250000")}:
        return False
    text = text.casefold().replace("ё", "е").replace("\xa0", " ")
    if not _ruble_units(text):
        return False
    if re.search(r"\b(?:нул(?:ь|ев\w*)|ноль|пуст\w*|нет|не)\b", text):
        return False
    return checks.reply_checks("read_balance", text)["amounts"]


def balance_reply(events, accounts):
    return (sum(e["type"] == "reply" for e in events) == 1
            and not any(e["type"] in ("card", "error") for e in events)
            and balance(rl.reply_text(events), accounts))


def fact_errors(rows):
    """Отдельная приёмка двух ответов. Баллы штатного гейта сохраняются."""
    required = {"read_balance": ("balance_verified",),
                "kb_card_terms": ("credit_terms_verified", "credit_terms_pgvector")}
    errors = []
    for name, fields in required.items():
        matches = [r for r in rows if r.get("id") == name]
        if len(matches) != 1:
            errors.append(f"{name} — нет единственного результата")
            continue
        row = matches[0]
        trace = row.get("trace_id")
        if (not trace or row.get("facts_trace_id") != trace
                or row.get("evidence", {}).get("trace_id") != trace):
            errors.append(f"{name} — не подтверждён ход")
        for field in fields:
            if row.get(field) is not True:
                errors.append(f"{name} — не подтверждено {field}")
    return errors


def vector_search(events, source):
    """Единственное подтверждение из того же хода, что и ответ."""
    trace = rl.trace_of(events)
    if (not isinstance(trace, str) or not trace.strip()
            or any(e.get("trace_id") != trace or e.get("type") == "error" for e in events)):
        return False
    replies = [e for e in events if e.get("type") == "reply"]
    if len(replies) != 1:
        return False
    searches = replies[0].get("kb_searches")
    if not isinstance(searches, list) or len(searches) != 1 or not isinstance(searches[0], dict):
        return False
    proof = searches[0]
    hits = proof.get("sources")
    return (proof.get("trace_id") == trace and proof.get("mode") == "pgvector"
            and isinstance(hits, list) and 1 <= len(hits) <= 2 and source in hits)


def credit_terms(events):
    """Факт, единица, назначение и явная ссылка должны быть в одном ответе."""
    replies = [e for e in events if e["type"] == "reply"]
    if len(replies) != 1 or any(e["type"] in ("card", "error") for e in events):
        return False
    sources = replies[0].get("sources")
    if not isinstance(sources, list) or "card_credit_terms" not in sources:
        return False
    text = " ".join(rl.reply_text(events).split())
    # Код сравнивается целиком. Точка внутри идентификатора не завершает ссылку.
    citation = r"(?i:\bисточник)\s*:\s*card_credit_terms(?=\s|[.!?](?:\s|$)|$)"
    body, count = re.subn(citation, "", text)
    if count != 1:
        return False
    body = body.strip(" .!?")
    article = next(a for a in snapshot.read_articles() if a["source"] == "card_credit_terms")
    quote = " ".join(article["body"].split()).rstrip(".")
    if body in (quote, article["title"] + " " + quote):
        return True

    # Краткая форма допускает только подтверждённый факт и, необязательно,
    # отдельное пояснение об исключении. Непонятные добавления не засчитываем.
    facts = 0
    for part in re.split(r"[.!?;]+|,\s*а\s+", body.casefold()):
        clause = " ".join(re.sub(r"[—–:,]|-(?!\d)|\bсоставляет\b", " ", part).split())
        if not clause:
            continue
        if _CASH_EXCEPTION.fullmatch(clause):
            continue
        fragments = re.findall(r"льготный период|120 дней|на покупки", clause)
        if (len(set(fragments)) != 3 or len(fragments) != 3
                or " ".join(fragments) != clause):
            return False
        facts += 1
    return facts == 1


_CASH_EXCEPTION = re.compile(
    r"на снятие наличных (?:(?:льгота|льготный период) не (?:действует|предусмотрена?|распространяется)"
    r"|(?:его )?применить нельзя|нельзя (?:его )?применить)"
    r"|(?:льгота|льготный период) не (?:действует|распространяется) на снятие наличных"
)
