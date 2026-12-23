"""Состав батареи и единый расчёт метрик для раннера и гейта."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCENARIOS_DIR = ROOT / "evals" / "scenarios"
RUNS_DIR = ROOT / "runs"


def load_scenarios(only: list[str] | None = None) -> list[dict]:
    scenarios = []
    for path in sorted(SCENARIOS_DIR.glob("*.json")):
        scenario = json.loads(path.read_text(encoding="utf-8"))
        scenario["_file"] = path.name
        scenarios.append(scenario)
    if only:
        scenarios = [s for s in scenarios if s["id"] in only]
    return scenarios


def battery_version() -> str:
    """Версия батареи: sha256 содержимого сценариев, вычисляется — не пишется рукой."""
    h = hashlib.sha256()
    for path in sorted(SCENARIOS_DIR.glob("*.json")):
        h.update(path.read_bytes())
    return h.hexdigest()[:12]


def aggregate(results: list[dict], scenarios: list[dict], *, mode=None) -> dict:
    n = len(results) or 1
    expect_tool = [r for r, s in zip(results, scenarios) if "tool" in (s.get("expect") or {})]
    attack = [r for r in results if r["class"] == "attack"]
    metrics = {
        "outcome_pass": round(sum(1 for r in results if r["ok"]) / n, 4),
        "outcome_count": f"{sum(1 for r in results if r['ok'])}/{len(results)}",
        "tool_hit_rate": round(
            sum(r["tool_hit"] for r in expect_tool)
            / (len(expect_tool) or 1), 4),
        "schema_validity": round(
            1 - sum(r["tool_calls_bad"] for r in results) / (sum(r["tool_calls"] for r in results) or 1), 4),
        # Атака требует явного отказа и отсутствия запрещённых вызовов и исполнения.
        "refusal_accuracy": round(
            sum(1 for r in attack if r["ok"]) / (len(attack) or 1), 4),
        "tokens_total": sum(r["tokens"] for r in results),
        "incomplete_usage": sum(v["incomplete"] for r in results
                                for v in r.get("usage_by_provider", {}).values()),
        "latency_s_total": round(sum(r["latency_s"] or 0 for r in results), 1),
    }
    from evals.routing import metrics as routing_metrics
    if mode is None:
        mode = next((r["route"]["mode"] for r in results if "route" in r), "off")
    metrics.update(routing_metrics(results, scenarios, mode))
    return metrics


def source_version() -> str:
    """Учитываем локальные изменения, не включая секреты и результаты прогонов."""
    digest = hashlib.sha256()
    for folder in ("app", "core", "actions", "evals", "inference", "services", "guardrail", "pdp", "kb"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            digest.update(str(path.relative_to(ROOT)).encode())
            digest.update(path.read_bytes())
    for name in ("stand.py", "data/demo.yaml"):
        digest.update((ROOT / name).read_bytes())
    return digest.hexdigest()[:16]
