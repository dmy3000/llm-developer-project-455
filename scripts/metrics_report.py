"""Отчёт по рантайму: llm_calls за период — латентность, токены, стоимость.

    python -m scripts.metrics_report                  # за последние сутки
    python -m scripts.metrics_report --hours 168      # за неделю
    python -m scripts.metrics_report --server http://127.0.0.1:8081
                                      # + живые счётчики llama-server

Стоимость: облако — цены из .env (LLM_CLOUD_PRICE_IN/OUT), локаль —
оценка владения (LLM_LOCAL_RUB_PER_1M, электричество+амортизация).
Это отчёт по факту: числа берутся из llm_calls, не из модели.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import economics as ec  # noqa: E402


def _percentile(values: list[float], p: int) -> float:
    ordered = sorted(values)
    return ordered[int(p / 100 * (len(ordered) - 1))] if ordered else 0.0


def aggregates(rows, prices):
    groups = defaultdict(list)
    for r in rows:
        groups[r["provider"], r["model"]].append(r)
    lines = ["| Провайдер | Модель | Вызовы | Вход | Выход | p50, мс | p95, мс | ₽ |",
             "|---|---|---:|---:|---:|---:|---:|---:|"]
    for (provider, model), items in sorted(groups.items()):
        latency = [c["latency_ms"] for c in items]
        lines.append(f"| {provider} | {model} | {len(items)} | {sum(c['input_tokens'] for c in items)} "
                     f"| {sum(c['output_tokens'] for c in items)} | {_percentile(latency, 50)} "
                     f"| {_percentile(latency, 95)} | {prices.cost(items):.6f} |")
    return lines


def comparison(profiles, prices):
    lines = [prices.label()]
    for name in ec.PROFILES:
        profile = profiles[name]
        rows = ec.calls(profile)
        turns = profile["turns"]
        active = sum(bool(t["calls"]) for t in turns)
        total = prices.cost(rows)
        lines.extend(["", f"### {name} · `{profile['run_id']}`", "",
                      *aggregates(rows, prices), "",
                      f"Итого {total:.6f} ₽ за {len(turns)} ходов. В среднем {total/len(turns):.8f} ₽, "
                      f"по {active} ходам с генерацией {total/active:.8f} ₽.", ""])
    hybrid = profiles["hybrid"]
    routes = Counter((t["track"], c["provider"]) for t in hybrid["turns"] for c in t["calls"])
    lines += ["Локальная доля вызовов гибрида — " + str(ec.local_share(ec.calls(hybrid))) + ".",
              ", ".join(f"{t} ({p}) — {n}" for (t, p), n in sorted(routes.items())) + ".", "",
              "### Сценарии", "",
              "В каждой ячейке указаны вызовы, токены (вход/выход) и переменные расходы в ₽.", "",
              "| Сценарий | Облако | Локаль | Гибрид |", "|---|---:|---:|---:|"]
    index = {name: {turn["id"]: turn["calls"] for turn in profiles[name]["turns"]}
             for name in ec.PROFILES}
    for key in sorted(index["hybrid"]):
        cells = [f"`{key}`"]
        for name in ec.PROFILES:
            calls = index[name][key]
            cells.append(f"{len(calls)} · {sum(c['input_tokens'] for c in calls)}/"
                         f"{sum(c['output_tokens'] for c in calls)} · {prices.cost(calls):.6f}")
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def report(hours: int, until=None) -> None:
    prices = ec.Prices.load()
    label, rows = ec.window(hours, until)
    print(label)
    if not rows:
        print("За период нет вызовов LLM.")
        return
    dialogs = len({c["trace_id"] for c in rows})
    print(prices.label())
    print(*aggregates(rows, prices), sep="\n")
    print(f"Всего {len(rows)} вызовов, {dialogs} ходов с LLM. "
          f"Средняя переменная стоимость хода {prices.cost(rows)/dialogs:.8f} ₽.")


def server_metrics(base_url: str) -> None:
    """Живые счётчики llama-server (/metrics, prometheus-текст); иначе skip."""
    try:
        import httpx

        with httpx.Client(trust_env=False, timeout=5) as client:
            r = client.get(f"{base_url.rstrip('/')}/metrics")
        if r.status_code != 200:
            print(f"\n/metrics недоступен на {base_url} (стек без prometheus-эндпоинта) — skip")
            return
    except Exception:  # noqa: BLE001
        print(f"\n/metrics недоступен на {base_url} — skip")
        return
    interesting = {}
    for line in r.text.splitlines():
        for key in ("llamacpp:prompt_tokens_total", "llamacpp:prediction_tokens_total",
                    "llamacpp:prompt_tokens_seconds_total", "llamacpp:prediction_seconds_total"):
            if line.startswith(key):
                interesting[key.split(":")[1].replace("_total", " total")] = line.split()[-1]
    print(f"\nживые счётчики llama-server ({base_url}):")
    for key, value in interesting.items():
        print(f"  {key}: {value}")


def main() -> None:
    parser = argparse.ArgumentParser()
    ec.source_options(parser)
    parser.add_argument("--server", default="", help="http://127.0.0.1:8081 — добавить /metrics")
    args = parser.parse_args()
    try:
        profiles = ec.selected(args)
        if profiles:
            print(comparison(profiles, ec.Prices.load()))
        else:
            report(args.hours if args.hours is not None else 24, args.until)
    except (ValueError, KeyError, TypeError, OSError, ArithmeticError) as exc:
        parser.error(str(exc))
    if args.server:
        server_metrics(args.server)


if __name__ == "__main__":
    main()
