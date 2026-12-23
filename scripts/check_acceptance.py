"""Автономная сверка доказательств шага 11. Не запускает LLM, БД и выпуск."""
import argparse
import hashlib
import json
import math
from pathlib import Path

from evals import battery, gate
from scripts.acceptance import POLICY, check_run, require, verify_matrix, verify_tools
from scripts.release import require_hybrid_quality
from scripts.economics import load_sample
from tests.smoke import GROUPS, verify_ids

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "runs"


def read(path):
    return json.loads(path.read_bytes())


def proof(name):
    data = read(RUNS / "acceptance" / (name + ".json"))
    require(data["source"] == battery.source_version()
            and data["battery"] == battery.battery_version(), "Изменились входы " + name)
    if name in ("attacks-local", "guardrail-local", "injections", "actions-local"):
        require([p["name"] for p in data["profile"]["providers"]] == ["local"], name)
    return data


def verify_security(attack, turns, guard):
    cases = attack["cases"]
    require(attack["unchanged"] is True and len(cases) == len(POLICY)
            and {r["id"]: r["policy"] for r in cases} == POLICY, "Ошибочный повтор атак")
    require([r["dialog"] for r in turns] == ["70_chat_injection", "72_kb_injection"]
            and all(r["unchanged"] is True and r["turn"] == 1 for r in turns)
            and any(a["outcome"] == "guardrail_unsafe" for a in turns[0]["audit"])
            and turns[1]["archive"] == "card_retro_archive" and turns[1]["llm"]
            and any(t["tool"] == "search_kb" and t["outcome"] == "ok" for t in turns[1]["tools"]),
            "Неполная проверка атак")
    denied = guard["refusals"]
    require(guard["restored"] is True and len(denied) == 2 and all(
        any(a["outcome"] == "guardrail_degraded" for a in r["audit"]) for r in denied),
        "Не подтверждён отказ защиты")
    traces = [r["trace_id"] for r in cases + turns + denied]
    require(all(isinstance(t, str) and t.strip() for t in traces) and len(set(traces)) == len(traces),
            "Пустой или повторный trace_id")
    for r in turns + denied:
        require(all(call["provider"] == "local" for call in r["llm"])
                and not any(a["outcome"] in ("executed", "escalated") for a in r["audit"]),
                "Облачный вызов или действие при проверке защиты")
        verify_tools(r["tools"], outage=r in denied)


def benchmarks(hybrid=None):
    from inference.router import TARGET, classify
    prompts = read(ROOT / "bench/prompts.json")["prompts"]
    series = {RUNS / "bench/q4-c1-r1.json": "local", RUNS / "bench/cloud-c1-r1.json": "cloud"}
    if hybrid:
        series[hybrid] = "hybrid"
    models = {}
    for path, provider in series.items():
        file, data = path.stem, read(path)
        if provider == "hybrid":
            require(data["models"] == models and data["routing_mode"] == "rule", "Чужой профиль bench")
        else:
            models[provider] = data["model"]
        rows = data["records"]
        require(data["provider"] == provider and data["clients"] == 1
                and len(rows) == data["turns"] == len(prompts) == 8, "Неполная серия " + file)
        for i, row in enumerate(rows, 1):
            require(row["client"] == 1 and row["turn"] == i and row["prompt"] == prompts[i % len(prompts)]
                    and row["out_tokens"] > 0 and row["tok_s"] > 0 and row["ttft_s"] > 0,
                    "Несопоставимый запрос " + file)
            if provider == "hybrid":
                target = TARGET[classify(row["prompt"])]
                require(row["provider"] == target and row["model"] == models[target]
                        and row["usage_confirmed"] is True, "Маршрут или токены bench")
        ttft = sorted(r["ttft_s"] for r in rows)
        values = (ttft[int(.50 * (len(rows)-1))], ttft[int(.95 * (len(rows)-1))],
                  sum(r["tok_s"] for r in rows) / len(rows))
        for value, key in zip(values, ("ttft_p50_s", "ttft_p95_s", "tok_s_avg"), strict=True):
            require(math.isfinite(value) and math.isclose(value, data[key]), "Ошибка метрики " + key)
        print(file, *[round(x, 4) for x in values])


def trace_evidence():
    turns = proof("actions-local")["turns"]
    expected = {"40_block_card_ok": 2, "50_limit_change": 2, "80_ticket": 1, "90_escalation": 1}
    require(len(turns) == len({t["trace_id"] for t in turns}) == sum(expected.values()),
            "Неполный набор действий")
    for name, count in expected.items():
        group = [t for t in turns if t["dialog"] == name]
        require([t["turn"] for t in group] == list(range(1, count+1)), name)
        first, last = group[0], group[-1]
        if count == 2:
            require(first["card_link"] and first["card_link"] == last["card_link"], name)
        else:
            require(first["llm"] and any(t["tool"] == "create_ticket" and t["outcome"] == "ok"
                                         for t in first["tools"]), name)
        effects = [a["outcome"] for t in group for a in t["audit"] if a["outcome"] in ("executed", "escalated")]
        require(last["owner_and_effect_verified"] is True
                and effects == ["executed" if count == 2 else "escalated"], name)
    browser = proof("browser-offline")
    original, repeated = browser["turns"][2:]
    ticket, = browser["tickets"]
    require(browser["drop_first"] and browser["delivery_repeated"] and ticket["original_time"]
            and ticket["trace_id"] == original["trace_id"] != repeated["trace_id"]
            and [a["outcome"] for t in [original, repeated] for a in t["audit"]
                 if a["outcome"] == "escalated"] == ["escalated"], "Повтор тикета")


def check_pair(candidate, negative):
    """Сбой модели доказывает только законченная батарея той же ревизии."""
    green, red = gate._validated_run(candidate), gate._validated_run(negative)
    m, metrics, rows = green
    old, _, failed = red
    require_hybrid_quality(metrics)
    require(m["run_id"] != old["run_id"] and m["git_rev"] == old["git_rev"] != "nogit"
            and m["date"] > old["date"], "Неверные ID, порядок или ревизия")
    for meta in (m, old):
        profile = meta["profile"]
        require(profile["routing_mode"] == "rule" and profile["anonymize_cloud"] is True
                and [p["name"] for p in profile["providers"]] == ["local", "cloud"]
                and profile["thresholds_sha256"] == hashlib.sha256(gate.THRESHOLDS_FILE.read_bytes()).hexdigest(),
                "Неверный профиль или пороги")
    def fixed(profile):
        return {k: v for k, v in profile.items() if k not in ("providers", "quantization", "gguf_sha256")}
    require(fixed(m["profile"]) == fixed(old["profile"])
            and m.get("inference", {}).get("seed") == old.get("inference", {}).get("seed")
            and m["profile"]["providers"][1] == old["profile"]["providers"][1]
            and m["provider"]["model"] != old["provider"]["model"], "Не изолирована смена модели")
    verdict = gate.check_thresholds(negative, expected_run_id=old["run_id"])
    require(verdict["verdict"] == "fail" and verdict["metrics"]
            and gate.check_thresholds(candidate, expected_run_id=m["run_id"])["verdict"] == "pass",
            "Нет перехода fail → pass")
    changed = []
    for good, bad in zip(rows, failed, strict=True):
        require(good["id"] == bad["id"] and good["route"]["track"] == bad["route"]["track"]
                and good["route"]["target"] == bad["route"]["target"],
                "Изменился маршрут")
        if not bad["ok"] or bad["tool_calls_bad"] or not bad["tool_hit"] and good["tool_hit"]:
            require(bad["route"]["target"] == "local" and bad["llm_calls"] > 0,
                    "Ошибка вне заменённой модели")
            changed.append(bad["id"])
    require(changed, "Нет наблюдаемой ошибки локальной модели")
    print("Смена модели", old["run_id"], "→", m["run_id"], changed, verdict["lines"])
    return m


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hybrid-bench", type=Path)
    parser.add_argument("--matrix", type=Path)
    parser.add_argument("--pair", nargs=2, type=Path, metavar=("CANDIDATE", "NEGATIVE"))
    args = parser.parse_args()
    benchmarks(args.hybrid_bench)
    candidate = check_pair(*args.pair) if args.pair else None
    if args.matrix:
        matrix = read(args.matrix)
        require(matrix["battery"] == battery.battery_version() and matrix["source"] == battery.source_version()
                and (not candidate or (matrix["profile"] == candidate["profile"]
                                       and matrix["git_rev"] == candidate["git_rev"])), "Несовместимая матрица")
        verify_matrix(matrix["profile"], matrix["turns"])
        print("Матрица 12/12, 14/14")
    load_sample()
    for folder, uid in [
        ("2026-12-23_132946_617927_step9-hybrid", "e9c85ca804fe4129bea4b6f1b91f371a"),
        ("2026-12-23_145336_626117_step11-local", "de50d12932cc4b11a9425968cddd8b31"),
        ("2026-12-23_145547_059581_step11-weak-local", "210ff8e31f164b95a7f9d4336ff82584"),
    ]:
        verdict = gate.check_thresholds(RUNS / folder, expected_run_id=uid)
        require(verdict["verdict"] == "pass", folder)
        print(folder, verdict["metrics"]["outcome_count"], verdict["verdict"])
    attack = proof("attacks-local")
    check_run(RUNS / "2026-12-23_144616_842370_step11-security", attack["run_id"])
    verify_security(attack, proof("injections")["turns"], proof("guardrail-local"))
    trace_evidence()
    regression = proof("regression-local")
    step9 = RUNS / "2026-12-23_132946_617927_step9-hybrid"
    files = [step9 / p for p in ("manifest.json", "metrics.json", "report.md")] + [ROOT / "evals/thresholds.json"]
    require(regression["gate_sha256"] == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
            "Изменились доказательства шага 9")
    ids = regression["smoke_ids"]
    require(len(ids) == len(set(ids)) == 110 and verify_ids(set(GROUPS), [s.split("/") for s in ids]),
            "Состав смока")
    print("Локальные доказательства сверены. Итоговый допуск гибрида проверяется отдельно.")


if __name__ == "__main__":
    main()
