"""Один разбор вопроса для расширения поиска и ответа по каталогу."""
from dataclasses import dataclass
import re

from kb import snapshot


@dataclass(frozen=True)
class CardTerms:
    # Неоднозначный запрос требует уточнения, даже если в каталоге одна карта.
    article: dict | None = None
    debit_grace: bool = False


def _normalized(text: str) -> str:
    return " ".join(text.casefold().replace("ё", "е").split())


_CARD = re.compile(r"\b(?:(?:(?:кредитн\w*|дебетов\w*)\s+)?карт(?:а|ы|у|е|ой|ою)|кредитк(?:а|и|у|е|ой))\b")
_QUOTED = re.compile(r'«([^«»“”"]+)»|“([^«»“”"]+)”|"([^«»“”"]+)"')
GRACE = re.compile(r"льготн\w* период|беспроцентн|без (?:начисления )?процент|не платить процент|грейс")
_GENERAL = re.compile(
    r"(?:сейчас|сегодня|на данный момент|условия|"
    r"(?:можно )?не платить проценты за покупки|"
    r"(?:действует )?льготный период(?: на покупки)?)"
)
_PURPOSE = re.compile(r"(?:^|\s+)(?:для покупок|на покупки)$")


def resolve(message: str, *, include_debit_terms: bool = False) -> CardTerms | None:
    """None оставляет вопрос обычному агенту. Без статьи требуется уточнение."""
    text = _normalized(message)
    if re.search(r"блокир|снят|наличн|перевод|комисси|архив|просроч|вклад|ипотек|баланс|остаток", text):
        return None
    # Только при уже выбранном поиске по одному именованному продукту.
    service = "обслуживан" in text
    if service and (not include_debit_terms or not _QUOTED.search(text)
                    or not re.search(r"стоимост|сколько стоит|цен[ау]|бесплатн", text)
                    or re.search(r"спис|операци|выписк", text)):
        return None
    if service and len(_CARD.findall(text)) != 1:
        return None
    grace = bool(GRACE.search(text))
    if not service and not grace and not re.search(r"\bуслови", text):
        return None
    card = _CARD.search(text)
    if not card:
        return None

    # Первое название может предшествовать слову «карта».
    quoted = list(_QUOTED.finditer(text))
    if len(quoted) > 1 or re.search(r"\bсравн\w*\b|такие же условия,? как", text):
        return CardTerms()
    credit = card[0].startswith("кредит")
    debit = card[0].startswith("дебетов")
    suffix = _PURPOSE.sub("", text[card.end():].strip(" ?.!,")).strip()
    if not credit and not debit and not quoted and not suffix.startswith(("«", "“", '"')):
        return None
    if debit and not grace and not (quoted and include_debit_terms):
        return None

    if quoted:
        match = quoted[0]
        if re.search(r'[«»“”"]', _QUOTED.sub("", text)):
            return CardTerms()
        if match.start() >= card.end():
            if not suffix.startswith(match[0]) or (not service and
                    suffix[len(match[0]):].strip() not in ("", "сейчас", "сегодня")):
                return CardTerms()
        elif suffix and not _GENERAL.fullmatch(suffix):
            return CardTerms()
        name = next(part for part in match.groups() if part).strip()
    elif any(c in text for c in '«»“”"'):
        return CardTerms()
    elif not suffix or _GENERAL.fullmatch(suffix):
        name = None
    else:
        name = suffix

    matches = []
    for article in snapshot.read_articles():
        product = re.fullmatch(r'(.+ карта) «(.+)»', _normalized(article["title"]))
        if not product or (name is not None and product[2] != name):
            continue
        if product[1] == "кредитная карта" and not debit:
            matches.append(CardTerms(article))
        elif product[1] == "дебетовая карта" and not credit:
            if not grace and not include_debit_terms:
                return None
            matches.append(CardTerms(article, debit_grace=grace))
        elif not credit and not debit:
            return None
    return matches[0] if len(matches) == 1 else CardTerms()
