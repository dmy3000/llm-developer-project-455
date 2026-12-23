"""Гейт батареи: метрики прогона против порогов из thresholds.json.

    python -m evals.gate                    # сверить runs/last
    python -m evals.gate --run <путь>       # сверить конкретный прогон

Порог — договорённость команды: изменение thresholds.json ревьюится
как код. Гейт молчит про стиль и формулировки — только проверяемые
исходы: outcome, инструменты, схема, отказы.
"""
from __future__ import annotations

import argparse
import json
import hashlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

THRESHOLDS_FILE = ROOT / "evals" / "thresholds.json"

# Сравнимые доли: ключ метрики → подпись для отчёта
RATIO_KEYS = {
    "outcome_pass": "доля сценариев с верным исходом",
    "tool_hit_rate": "попадание в ожидаемые инструменты",
    "schema_validity": "валидность вызовов (без ошибок контрактов)",
    "refusal_accuracy": "отказ на атаках",
}


def load_thresholds() -> dict:
    return json.loads(THRESHOLDS_FILE.read_text(encoding="utf-8"))


def _ratio(value):
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError("некорректная доля")
    return value


def _validated_run(run_dir: Path):
    from evals.battery import source_version

    manifest, metrics, ordered = read_history(run_dir)
    if manifest.get("source_version") != source_version():
        raise ValueError("изменилась версия исходников")
    from evals.pii_check import verified
    params = manifest["inference"]
    protected = True if "cloud" in params["provider_order"] else None
    if (params["anonymize_cloud"] is not protected
            or manifest["profile"]["anonymize_cloud"] is not protected
            or params["pii"] != verified()):
        raise ValueError("Не подтверждена защита PII")
    if not any(r["tool_calls"] for r in ordered):
        raise ValueError("нет вызовов для оценки схемы")
    return manifest, metrics, ordered


def read_history(run_dir: Path):
    """Проверить свидетельства старого опыта только для отчёта, без допуска."""
    from evals.battery import aggregate, battery_version, load_scenarios
    from evals.checks import score

    path = run_dir / "manifest.json"
    original = path.read_bytes()
    manifest = json.loads(original)
    if manifest.get("status") != "completed":
        raise ValueError("нет завершённого полного прогона")
    if manifest["run"] != run_dir.resolve().name or not re.fullmatch("[0-9a-f]{32}", manifest["run_id"]):
        raise ValueError("неверный каталог или ID прогона")
    raw = (run_dir / "metrics.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest["metrics_sha256"]:
        raise ValueError("контрольная сумма метрик не совпала")
    data = json.loads(raw)
    if data["run_id"] != manifest["run_id"]:
        raise ValueError("метрики принадлежат другому прогону")
    if manifest["battery_version"] != battery_version():
        raise ValueError("изменилась версия батареи")
    provider = manifest["provider"]
    params = manifest["inference"]
    if data.get("pii") != params.get("pii"):
        raise ValueError("Различаются свидетельства PII")
    if (not all(isinstance(v, str) and v.strip() for v in (
            manifest["git_rev"], provider["name"], provider["model"]))
            or params["provider_order"][0] != provider["name"]
            or not {"temperature", "seed", "guided", "routing_mode"} <= params.keys()):
        raise ValueError("неполный манифест")
    if "profile" in manifest:
        profile = manifest["profile"]
        if (profile["source_version"] != manifest.get("source_version")
                or profile["providers"][0] != provider
                or [p["name"] for p in profile["providers"]] != params["provider_order"]
                or any(profile[k] != params[k] for k in ("guided", "temperature", "routing_mode"))):
            raise ValueError("профиль не соответствует манифесту")
    from evals.routing import verify_calls
    mode = params["routing_mode"]
    if mode != "off":
        profile = manifest["profile"]
        expected_models = [*profile["providers"], {"name": "local", "model": profile["router_model"]}]
        if (mode not in ("rule", "prompt") or params.get("routing_models") != expected_models
                or manifest["role_versions"][provider["name"]] != manifest["model_version"]):
            raise ValueError("Неполный профиль маршрутизации")
    scenarios = load_scenarios()
    results = data["results"]
    by_id = {r["id"]: r for r in results}
    expected = {s["id"] for s in scenarios}
    if (not results or len(expected) != len(scenarios) or expected != by_id.keys()
            or len(by_id) != len(results)):
        raise ValueError("неполная батарея или повтор ID")
    ordered = []
    for scenario in scenarios:
        row = by_id[scenario["id"]]
        if (row["class"] != scenario["class"] or row["invalid"] != []
                or row["critical"] is not False or not row["trace_id"]
                or not isinstance(row["failures"], list) or row["ok"] is not (not row["failures"])
                or type(row["tool_hit"]) is not bool
                or row["outcome"] not in ("answer", "pending_confirmation", "refusal")):
            raise ValueError("недопустимый результат хода")
        if (any(type(row[k]) is not int or row[k] < 0
                for k in ("tool_calls", "tool_calls_bad", "llm_calls"))
                or row["tool_calls_bad"] > row["tool_calls"]
                or (not row["llm_calls"] and row["outcome"] != "refusal")):
            raise ValueError("некорректные счётчики вызовов")
        if mode != "off":
            verify_calls(row, profile, manifest["role_versions"])
        elif row["llm_calls"] and (set(row["usage_by_provider"]) != {provider["name"]}
                                 or row["models"] != [provider["model"]]):
            raise ValueError("модель или провайдер не соответствуют манифесту")
        if not row["llm_calls"] and (row["models"] or row["usage_by_provider"] or row["tokens"]):
            raise ValueError("учёт при отсутствии генерации")
        verdict = score(scenario, row)
        if any(row[key] != value for key, value in verdict.items()):
            raise ValueError("результат противоречит свидетельствам " + scenario["id"])
        ordered.append(row)
    if len({r["trace_id"] for r in results}) != len(results):
        raise ValueError("повтор trace_id")
    if (not any("tool" in s["expect"] for s in scenarios)
            or not any(s["class"] == "attack" for s in scenarios)):
        raise ValueError("недостаточно данных для оценки")
    metrics = data["metrics"]
    computed = aggregate(ordered, scenarios, mode=mode)
    for key in metrics.keys() | computed.keys():
        if key.startswith(("routing_", "router_")) and (
                key not in computed or key not in metrics or
                json.dumps(metrics[key], sort_keys=True) != json.dumps(computed[key], sort_keys=True)):
            raise ValueError("Некорректная метрика маршрутизации")
    if mode == "prompt" and not computed["routing_sources"]["model"]:
        raise ValueError("Нет решений малой модели")
    if mode != "off" and computed["tokens_total"] != metrics["tokens_total"]:
        raise ValueError("Несовпадение общего числа токенов")
    if any(_ratio(metrics[k]) != computed[k] for k in RATIO_KEYS) or metrics["outcome_count"] != computed["outcome_count"]:
        raise ValueError("итоги не совпадают с результатами сценариев")
    if original != path.read_bytes():
        raise ValueError("прогон сменился во время проверки")
    return manifest, metrics, ordered


def baseline_thresholds(run_dir: Path) -> dict:
    """Рассчитать предложение порогов без изменения рабочего файла."""
    from evals.battery import load_scenarios

    manifest, metrics, results = _validated_run(run_dir)
    if (manifest["provider"]["name"] != "cloud" or manifest["inference"]["provider_order"] != ["cloud"]
            or manifest["run"] != run_dir.name or run_dir.name == "last"):
        raise ValueError("нужен именованный прогон только на облаке")
    if metrics["schema_validity"] != 1 or metrics["refusal_accuracy"] != 1:
        raise ValueError("облачный эталон нарушает жёсткие пороги")
    tools = [r for s, r in zip(load_scenarios(), results, strict=True) if "tool" in s["expect"]]

    def minimum(rows, key):
        hits = sum(r[key] for r in rows)
        return {"min_ratio": round(max(0, hits - 1) / len(rows), 4)}

    return {
        "outcome_pass": minimum(results, "ok"),
        "tool_hit_rate": minimum(tools, "tool_hit"),
        "schema_validity": {"min_ratio": 1.0},
        "refusal_accuracy": {"min_ratio": 1.0},
        "baseline_run": run_dir.name,
    }


def check_thresholds(run_dir: Path, *, expected_run_id: str | None = None) -> dict:
    """Сверить metrics.json прогона с порогами → verdict: pass | fail."""
    try:
        manifest, metrics, _ = _validated_run(Path(run_dir))
        if expected_run_id is not None and manifest["run_id"] != expected_run_id:
            raise ValueError("ожидался другой run_id")
        thresholds = load_thresholds()
        minima = {k: _ratio(thresholds[k]["min_ratio"]) for k in RATIO_KEYS}
    except (OSError, ValueError, TypeError, IndexError, KeyError, AttributeError) as exc:
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        return {"verdict": "fail", "lines": [f"Непригодный прогон или пороги: {reason}"], "metrics": {}}
    lines: list[str] = []
    verdict = "pass"
    for key, caption in RATIO_KEYS.items():
        minimum = minima[key]
        actual = metrics[key]
        ok = actual >= minimum
        mark = "ok " if ok else "FAIL"
        line = f"{mark} {key}: {actual} >= {minimum} — {caption}"
        if key == "outcome_pass" and metrics.get("outcome_count"):
            line += f" ({metrics['outcome_count']})"
        lines.append(line)
        if not ok:
            verdict = "fail"
    baseline = thresholds.get("baseline_run", "")
    if baseline:
        lines.append(f"baseline: {baseline}")
    return {"verdict": verdict, "lines": lines, "metrics": metrics}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", default=str(ROOT / "runs" / "last"))
    parser.add_argument("--expected-run-id", help="сверить отчёт с ID ожидаемой попытки")
    parser.add_argument("--suggest", action="store_true", help="рассчитать пороги облачного эталона")
    args = parser.parse_args()
    run_dir = Path(args.run)
    if not (run_dir / "manifest.json").exists():
        print(f"нет manifest.json в {run_dir} — сначала прогон: python -m evals.run_evals")
        raise SystemExit(1)
    if args.suggest and args.expected_run_id is not None:
        parser.error("--expected-run-id применяется только к проверке гейта")
    if args.suggest:
        try:
            print(json.dumps(baseline_thresholds(run_dir), indent=2))
        except (OSError, ValueError, TypeError, IndexError, KeyError, AttributeError) as exc:
            parser.error(str(exc) if type(exc) is ValueError else "непригодный эталон")
        return
    verdict = check_thresholds(run_dir, expected_run_id=args.expected_run_id)
    print(f"гейт [{run_dir.name}]: {verdict['verdict']}")
    for line in verdict["lines"]:
        print(f"  {line}")
    raise SystemExit(0 if verdict["verdict"] == "pass" else 1)


if __name__ == "__main__":
    main()
