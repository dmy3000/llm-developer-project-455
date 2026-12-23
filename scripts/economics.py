"""Цены, проверка измерений и выбор источника для отчётов об экономике."""
from __future__ import annotations

import hashlib
import json
import os
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D, InvalidOperation
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "docs/economics-input.json"
PROFILES = ("cloud", "local", "hybrid")
FIELDS = ("provider", "model", "model_version", "input_tokens", "output_tokens", "latency_ms")
MILLION = D(10**6)


def number(value):
    try:
        n = D(value)
    except (InvalidOperation, TypeError):
        raise ValueError("Ожидалось число") from None
    if not n.is_finite() or n < 0:
        raise ValueError("Нужно конечное неотрицательное число")
    return n


class Prices(NamedTuple):
    cloud_in: D
    cloud_out: D
    local: D

    @classmethod
    def load(cls):
        from core import config  # noqa: F401 — загружает .env проекта
        return cls(number(os.getenv("LLM_CLOUD_PRICE_IN_RUB_PER_1M", "60")),
                   number(os.getenv("LLM_CLOUD_PRICE_OUT_RUB_PER_1M", "180")),
                   number(os.getenv("LLM_LOCAL_RUB_PER_1M", "2")))

    def cost(self, rows):
        total = D(0)
        for row in rows:
            check_call(row)
            rates = (self.cloud_in, self.cloud_out) if row["provider"] == "cloud" else (self.local, self.local)
            total += row["input_tokens"] * rates[0] + row["output_tokens"] * rates[1]
        return total / MILLION

    def label(self):
        return (f"Ставки в ₽ за миллион токенов — облако {self.cloud_in} вход / "
                f"{self.cloud_out} выход, локаль {self.local}.")


def check_call(row):
    if row["provider"] not in ("cloud", "local") or not row["model"]:
        raise ValueError("Нет тарифа для провайдера или не указана модель")
    if any(type(row[k]) is not int or row[k] < 0 for k in FIELDS[3:]):
        raise ValueError("Неполные или некорректные данные генерации")


def source_options(parser):
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--step9", action="store_true", help="проверить три прогона по llm_calls")
    source.add_argument("--snapshot", type=Path, help="явный автономный режим, JSON измерений")
    source.add_argument("--hours", type=int, help="интервал в часах, по умолчанию 24")
    parser.add_argument("--until", type=datetime.fromisoformat, help="конец интервала ISO 8601 с зоной")


def window(hours=24, until=None):
    from core import db

    end = until or datetime.now(timezone.utc)
    if hours <= 0 or end.tzinfo is None:
        raise ValueError("Нужны положительный период и часовой пояс")
    start = end - timedelta(hours=hours)
    rows = db.fetchall("select trace_id, provider, model, model_version, input_tokens, output_tokens, "
                       "latency_ms from llm_calls where ts >= %s and ts < %s order by id", (start, end))
    for row in rows:
        check_call(row)
        if not (row["trace_id"] or "").strip():
            raise ValueError("В журнале есть вызов без trace_id")
    return f"Период [{start.isoformat()}, {end.isoformat()})", rows


def signature(data):
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def calls(profile):
    return [c for turn in profile["turns"] for c in turn["calls"]]


def load_sample(path=SNAPSHOT, *, verify_db=False):
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.pop("sha256") != signature(data):
        raise ValueError("Контрольная сумма выборки не совпала")
    profiles = data["profiles"]
    if set(profiles) != set(PROFILES):
        raise ValueError("Нужны три конфигурации")
    series = {p.get("series", "step9") for p in profiles.values()}
    if series not in ({"regular"}, {"step9"}):
        raise ValueError("Нельзя смешивать штатные измерения и диагностики")
    expected = Counter()
    traces = set()
    scenarios = set()
    for name in PROFILES:
        profile = profiles[name]
        turns = profile["turns"]
        ids = {turn["id"] for turn in turns}
        if (len(turns) != 10 or len(ids) != 10 or (scenarios and ids != scenarios)
                or profile["accepted"] != (profile["original"] if series == {"regular"} else 10)
                or sum(t["original"] for t in turns) != profile["original"]
                or sum(bool(t["calls"]) for t in turns) != 8):
            raise ValueError("Неполная батарея или повтор сценария")
        scenarios = ids
        for turn in turns:
            trace = turn["trace_hash"]
            if trace in traces:
                raise ValueError("Повтор хода в выборке")
            traces.add(trace)
            if bool(turn["calls"]) == bool(turn.get("blocked")):
                raise ValueError("Состав вызовов не соответствует исходу")
            for c in turn["calls"]:
                check_call(c)
                if name != "hybrid" and c["provider"] != name:
                    raise ValueError("Чужой провайдер в диагностике")
                expected[trace, *(c[k] for k in FIELDS)] += 1
    if verify_db:
        from core import db
        # В переносимом файле нет исходных идентификаторов клиента и хода.
        rows = db.fetchall("""
            select encode(sha256(convert_to(trace_id, 'UTF8')), 'hex') as trace_hash,
                   provider, model, model_version, input_tokens, output_tokens, latency_ms
            from llm_calls where encode(sha256(convert_to(trace_id, 'UTF8')), 'hex') = any(%s)
        """, (sorted(traces),))
        actual = Counter((r["trace_hash"], *(r[k] for k in FIELDS)) for r in rows)
        if actual != expected:
            raise ValueError("Состав или измерения llm_calls отличаются от выборки шага 9")
        measured = defaultdict(list)
        for row in rows:
            measured[row.pop("trace_hash")].append(row)
        for profile in profiles.values():
            for turn in profile["turns"]:
                turn["calls"] = measured[turn["trace_hash"]]
    return profiles


def selected(args):
    if args.snapshot or args.step9:
        if args.until:
            raise ValueError("Для фиксированной выборки период не задаётся")
        return load_sample(args.snapshot or SNAPSHOT, verify_db=args.step9)
    return None


def local_share(rows):
    if not rows:
        raise ValueError("Нет генераций для расчёта доли")
    return D(sum(c["provider"] == "local" for c in rows)) / len(rows)
