"""Одна разметка и одна проверка для CLI, смока и допуска к выпуску."""
import hashlib
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from inference.anonymizer import mask_text, vocabulary  # noqa: E402

CASES_FILE = ROOT / "evals" / "pii_cases.json"
# Ручной эталон, независимый от регулярных выражений анонимизатора.
EXPECTED = {
    "phone_digits": "Контакт [PHONE], сумма 2500 ₽.",
    "phone_spaces": "Звонок [PHONE] от 12.02.2026",
    "phone_brackets": "Телефон [PHONE]!",
    "email": "Почта [EMAIL].",
    "email_plus": "Напишите на [EMAIL], пожалуйста.",
    "name": "[NAME] выбрал карту Лимит.",
    "full_name": "Клиент [NAME].",
    "full_case": "ФИО: [NAME]!",
    "card": "Карта [CARD] активна",
    "card_spaces": "Карта [CARD] (•4417)",
    "account": "Счёт [ACCOUNT] в рублях",
    "account_groups": "Счёт [ACCOUNT] закрыт",
    "keep_card": "Не блокируй •4417. Покажи лимит карты 4417.",
    "keep_text": "На 10.02.2026 доступно 135 000 ₽ по карте Лимит.",
    "mixed": "[NAME], не блокируй •4417. [EMAIL] и снова [EMAIL].",
}


def validate(cases):
    if not isinstance(cases, list) or len(cases) != len(EXPECTED):
        raise ValueError("Неполная PII-батарея")
    seen = set()
    for c in cases:
        if not isinstance(c, dict) or set(c) != {"id", "text", "must_mask", "must_keep"}:
            raise ValueError("Некорректные поля PII")
        key, text, hide, keep = (c[k] for k in ("id", "text", "must_mask", "must_keep"))
        if (not isinstance(key, str) or key not in EXPECTED or key in seen
                or not isinstance(text, str) or not text.strip()
                or not isinstance(hide, list) or not isinstance(keep, list) or not keep
                or any(not isinstance(x, str) or not x.strip() or x not in text for x in hide + keep)
                or len(set(hide + keep)) != len(hide + keep)
                or any(x in EXPECTED[key] or any(x in k or (k in x and k.isalnum()) for k in keep) for x in hide)
                or any(x not in EXPECTED[key] for x in keep)
                or not hide and (keep != [text] or text != EXPECTED[key])
                or key.startswith("keep_") != (not hide)):
            raise ValueError("Некорректная разметка PII")
        seen.add(key)


def leaked(part, masked):
    digits = re.sub(r"\D", "", part)
    if len(digits) >= 10:
        return digits in re.sub(r"\D", "", masked)
    return part.casefold() in masked.casefold()


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def measure(*, live=True):
    raw = CASES_FILE.read_bytes()
    cases = json.loads(raw)["cases"]
    validate(cases)
    # Гейт проверяет артефакты и без БД. На стенде сверяем реальный словарь с фикстурами.
    demo = yaml.safe_load((ROOT / "data/demo.yaml").read_bytes())
    names = vocabulary([c["name"] for c in demo["clients"]])
    if live and vocabulary() != names:
        raise ValueError("Словарь стенда отличается от учебного")
    leaks, changes = [], []
    for c in cases:
        key = c["id"]
        masked = mask_text(c["text"], names=names)
        expected = EXPECTED[key]
        if (any(leaked(x, masked) for x in c["must_mask"])
                or (c["must_mask"] and re.findall(r"\d+", masked) != re.findall(r"\d+", expected))):
            leaks.append(key)
        if masked != expected or any(x not in masked for x in c["must_keep"]):
            changes.append(key)
    n = len(cases)
    return dict(total=n, recall=n-len(leaks), precision=n-len(changes),
                leaks=leaks, changes=changes, cases_sha256=hashlib.sha256(raw).hexdigest(),
                expected_sha256=digest(EXPECTED), names_sha256=digest(names))


def notes(result):
    return " ".join(f"pii_{k}={result[k]}/{result['total']}" for k in ("precision", "recall"))


def verified(*, live=False):
    result = measure(live=live)
    if result["leaks"] or result["changes"]:
        raise ValueError("Не пройдена проверка PII")
    return result


def main():
    try:
        result = measure()
    except Exception:
        print("FAIL: ошибка разметки, словаря или обработки PII")
        return 1
    for kind in ("leaks", "changes"):
        for key in result[kind]:
            print(f"[FAIL] {key} {kind}")
    n = result["total"]
    print(f"pii: полнота {result['recall']}/{n}, точность {result['precision']}/{n}")
    return int(bool(result["leaks"] or result["changes"]))


if __name__ == "__main__":
    raise SystemExit(main())
