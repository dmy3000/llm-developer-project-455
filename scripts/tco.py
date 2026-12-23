"""Месячный TCO и окупаемость. Примеры запуска приведены в docs/economics.md."""
from __future__ import annotations

import argparse
import sys
from decimal import Decimal as D
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import economics as ec  # noqa: E402

HOURS_PER_MONTH = 24 * 30
DEFAULT_TOKENS_PER_TURN = 900
DEFAULT_CALLS_PER_DIALOG = 4
LABELS = ("Облако", "Локаль", "Гибрид")


def _avg_from_llm_calls() -> tuple[float, float]:
    """Совместимость с проверкой хранилища. CLI отдельно проверяет выборку."""
    from core import usage

    row = usage.averages()
    if not row or not row["calls"]:
        return DEFAULT_TOKENS_PER_TURN, DEFAULT_CALLS_PER_DIALOG
    if row["incomplete"]:
        raise ValueError(f"Неполный учёт токенов в {row['incomplete']} генерациях")
    return float(row["tok"]), row["calls"] / row["dialogs"]


def break_even(fixed, savings):
    if savings <= 0:
        return "break-even — локаль не становится дешевле при заданных ставках."
    # Сравниваем без округления до целых рублей, в том числе при точном равенстве.
    first = Fraction(fixed) // Fraction(savings) + 1
    return (f"break-even — равенство при {fixed/savings:.6f} диалогов в месяц. "
            f"Локаль дешевле с {first}.")


def table(fixed, rates, share, dialogs, *, measured=False):
    lines = ["| Конфигурация | Фиксированные, ₽ | Переменные, ₽ | Итого, ₽ | ₽ за диалог |",
             "|---|---:|---:|---:|---:|"]
    digits = 3 if measured else 0
    for label, base, price in zip(LABELS, (D(0), fixed, fixed * share), rates, strict=True):
        variable = dialogs * price
        total = base + variable
        lines.append(f"| {label} | {base:.{digits}f} | {variable:.{digits}f} | "
                     f"{total:.{digits}f} | {total/dialogs:.8f} |")
    return [*lines, "", break_even(fixed, rates[0] - rates[1])]


def forecast(args):
    prices = ec.Prices.load()
    dialogs = args.dialogs_per_month
    if dialogs <= 0 or args.amort_years <= 0:
        raise ValueError("Объём и срок амортизации должны быть положительными")
    capital = (args.rent_monthly if args.rent_monthly is not None
               else args.hardware_cost / (12 * args.amort_years))
    power = args.power_w / 1000 * HOURS_PER_MONTH * args.kwh_price
    share = args.local_share
    if share is not None and share > 1:
        raise ValueError("Доля локали должна лежать в [0, 1]")
    tokens, count = args.tokens_per_call, args.calls_per_dialog
    if (args.step9 or args.snapshot or args.from_llm_calls) and (tokens or count):
        raise ValueError("Используйте либо параметры вызовов, либо фактическую выборку")
    profiles = ec.selected(args)
    if profiles:
        actual = ec.local_share(ec.calls(profiles["hybrid"]))
        if share is not None and share != actual:
            raise ValueError(f"Доля расходится с измерениями, ожидается {actual}")
        share = actual
        rates = [prices.cost(ec.calls(profiles[k])) / len(profiles[k]["turns"]) for k in ec.PROFILES]
        sample = ("штатных профилей" if profiles["hybrid"].get("series") == "regular" else "шага 9")
        basis = f"Измеренные вызовы {sample}. Средние по всем десяти сценариям каждого профиля."
    else:
        share = D("0.8") if share is None else share
        if tokens and count:
            if args.hours is not None or args.until:
                raise ValueError("Период несовместим с заданными средними")
            basis = "Заданные средние."
            per_dialog = tokens * count
        else:
            basis, rows = ec.window(24 if args.hours is None else args.hours, args.until)
            if not rows:
                raise ValueError("Нет вызовов за период для расчёта TCO")
            n = len({r["trace_id"] for r in rows})
            total = D(sum(r["input_tokens"] + r["output_tokens"] for r in rows))
            per_dialog = (tokens * len(rows) / n if tokens else
                          total * count / len(rows) if count else total / n)
            basis += f" · {len(rows)} вызовов, {n} ходов с LLM."
        cloud = per_dialog * (D("0.8") * prices.cloud_in + D("0.2") * prices.cloud_out) / ec.MILLION
        local = per_dialog * prices.local / ec.MILLION
        rates = [cloud, local, share * local + (1 - share) * cloud]
        basis += f" Модель 80/20, {per_dialog:.4f} токенов на диалог."

    lines = ["## Месячный TCO", "", basis, "", prices.label(),
             f"Доля локальных вызовов — {share}. Оборудование или аренда — {capital:.2f} ₽/мес, "
             f"электричество — {power:.2f} ₽/мес.", ""]
    cases = [("Базовый расчёт", power, dialogs)]
    if profiles:
        cases += [("Двойной тариф электроэнергии", 2 * power, dialogs),
                  ("Половина нагрузки", power, dialogs / 2)]
    for title, electricity, volume in cases:
        lines += [f"### {title} · {volume} диалогов", "",
                  *table(capital + electricity, rates, share, volume, measured=bool(profiles)), ""]
    return "\n".join(lines)


def write_report(path, text):
    start, end = "<!-- tco:start -->", "<!-- tco:end -->"
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    if start in old or end in old:
        if old.count(start) != 1 or old.count(end) != 1 or old.index(start) >= old.index(end):
            raise ValueError("Повреждены границы блока TCO")
        text = old.partition(start)[0] + start + "\n" + text + end + old.partition(end)[2]
    elif old and not old.startswith("## Месячный TCO\n"):
        raise ValueError("Укажите пустой файл или выделите блок TCO в документе")
    path.write_text(text, encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    equipment = parser.add_mutually_exclusive_group()
    equipment.add_argument("--hardware-cost", type=ec.number, default=D(150000))
    equipment.add_argument("--rent-monthly", type=ec.number)
    for name, default in [("power-w", 450), ("kwh-price", 6), ("amort-years", 3),
                          ("dialogs-per-month", 50000), ("tokens-per-call", 0), ("calls-per-dialog", 0)]:
        parser.add_argument("--" + name, type=ec.number, default=D(default))
    parser.add_argument("--from-llm-calls", action="store_true", help="средние за период из БД")
    parser.add_argument("--local-share", type=ec.number, help="доля вызовов на локали, по умолчанию 0.8")
    parser.add_argument("--out", type=Path, help="файл Markdown")
    ec.source_options(parser)
    args = parser.parse_args()
    if args.from_llm_calls and args.snapshot:
        parser.error("Нельзя одновременно выбрать БД и файл")
    try:
        text = forecast(args)
        if args.out:
            write_report(args.out, text)
    except (ValueError, ArithmeticError, KeyError, TypeError, OSError) as exc:
        parser.error(str(exc))
    print(text, end="")


if __name__ == "__main__":
    main()
