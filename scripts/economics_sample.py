"""Сбор обезличенных измерений из трёх согласованных прогонов и учебной БД."""
import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

from core import db
from evals.gate import _validated_run
from scripts.economics import FIELDS, PROFILES, ROOT, SNAPSHOT, check_call, signature

RUNS = ROOT / "runs"
HYBRID = RUNS / "2026-12-23_132946_617927_step9-hybrid"
IDS = dict(cloud="0c6ea259311842ffb8960a4505a7e2b3", local="bd8aa5b94f8f432f84e19ea2f8d7adf5",
           hybrid="e9c85ca804fe4129bea4b6f1b91f371a")


def build():
    manifest, metrics, results = _validated_run(HYBRID)
    if (manifest["run_id"] != IDS["hybrid"] or metrics["routing_hits"] != 10
            or len(results) != 10 or not all(r["ok"] for r in results)):
        raise ValueError("Нет подтверждения результатов штатного прогона")
    tracks = {r["id"]: r["route"]["track"] for r in results}
    denied = {r["id"]: r["evidence"]["policy"] for r in results if not r["generations"]}
    profiles = {}
    seen = set()
    for name, run_id in IDS.items():
        if name == "hybrid":
            rows = results
            source = HYBRID / "metrics.json"
            original = sum(r["ok"] for r in rows)
        else:
            source = RUNS / "diagnostics" / f"{name}_only-{run_id}.json"
            diag = json.loads(source.read_text())
            rows = diag["rows"]
            original = sum(r["original"] for r in rows)
            if (diag["run_id"] != run_id or diag["mode"] != name + "_only"
                    or diag["profile"]["source_version"] != manifest["source_version"]
                    or diag["battery"] != manifest["battery_version"] or not diag["complete"]
                    or diag["facts"] or diag["original"] != original or diag["accepted"] != 10
                    or not all(r["accepted"] and r["notice_ok"] for r in rows)):
                raise ValueError("Диагностика не подтверждена")
        if len(rows) != 10 or {r["id"] for r in rows} != set(tracks):
            raise ValueError("Сценарии не совпадают")
        turns = []
        for r in rows:
            trace, route = r["trace_id"], r["route"]
            if (not trace or trace in seen or trace != route["trace_id"]
                    or route["track"] != tracks[r["id"]]):
                raise ValueError("Неоднозначный маршрут")
            seen.add(trace)
            calls = r["generations"] if name == "hybrid" else r["calls"]
            blocked = denied.get(r["id"])
            if bool(calls) == bool(blocked) or (route["source"] == "blocked") != bool(blocked):
                raise ValueError("Неподтверждённое отсутствие генерации")
            expected = []
            for c in calls:
                check_call(c)
                if trace != c["trace_id"] or c["provider"] != (route["target"] if name == "hybrid" else name):
                    raise ValueError("Вызов не соответствует профилю")
                expected.append(tuple(c[k] for k in FIELDS))
            db_calls = db.fetchall("select provider,model,model_version,input_tokens,output_tokens,latency_ms "
                                   "from llm_calls where trace_id=%s order by id", (trace,))
            if Counter(expected) != Counter(tuple(c[k] for k in FIELDS) for c in db_calls):
                raise ValueError(f"Расхождение с БД для {name}/{r['id']}")
            turns.append(dict(id=r["id"], track=route["track"], blocked=blocked,
                              trace_hash=hashlib.sha256(trace.encode()).hexdigest(),
                              outcome=r["outcome"] if name == "hybrid" else "accepted",
                              original=r["ok"] if name == "hybrid" else r["original"], calls=db_calls))
        profiles[name] = dict(run_id=run_id, source=str(source.relative_to(ROOT)),
                              source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                              original=original, accepted=len(turns), turns=turns)
    data = dict(battery=manifest["battery_version"], source_version=manifest["source_version"],
                profiles=profiles)
    return dict(data, sha256=signature(data))


def measured_calls(row, provider, model):
    calls = db.fetchall("select provider,model,model_version,input_tokens,output_tokens,latency_ms "
                        "from llm_calls where trace_id=%s order by id", (row["trace_id"],))
    for c in calls:
        check_call(c)
        if (c["provider"], c["model"]) != (provider, model):
            raise ValueError("Подмена провайдера или модели")
    usage = {provider: dict(input_tokens=sum(c["input_tokens"] for c in calls),
                            output_tokens=sum(c["output_tokens"] for c in calls),
                            incomplete=0)} if calls else {}
    if (len(calls) != row["llm_calls"] or usage != row["usage_by_provider"]
            or sorted({c["model_version"] or "" for c in calls}) != row["model_versions"]
            or sorted({c["model"] for c in calls}) != row["models"]):
        raise ValueError("Журнал генераций расходится с прогоном " + row["id"])
    if "generations" in row and calls != [{k: c[k] for k in FIELDS} for c in row["generations"]]:
        raise ValueError("Изменились измерения гибрида")
    return calls


def build_regular(paths):
    """Штатные прогоны без имитации отказов. Сохраняем и неуспешные исходы."""
    from scripts.release import require_hybrid_quality

    folders = {k: paths[k].resolve(strict=True) for k in PROFILES}
    if any(p.parent != RUNS or paths[k].is_symlink() for k, p in folders.items()):
        raise ValueError("Укажите постоянные каталоги прогонов в runs/")
    runs = {k: _validated_run(p) for k, p in folders.items()}
    hybrid, metrics, rows = runs["hybrid"]
    require_hybrid_quality(metrics)
    ref = hybrid["profile"]
    models = {p["name"]: p["model"] for p in ref["providers"]}
    if list(models) != ["local", "cloud"] or ref["routing_mode"] != "rule":
        raise ValueError("Ожидался гибрид rule")
    routes = {r["id"]: r["route"] for r in rows}
    profiles, seen = {}, set()
    if len({m["run_id"] for m, _, _ in runs.values()}) != len(PROFILES):
        raise ValueError("Повтор ID прогона")
    for name, (m, _, results) in runs.items():
        profile = m["profile"]
        if ("diagnostic" in profile or any(profile[k] != ref[k] for k in ("temperature", "guided"))
                or m["inference"]["seed"] != hybrid["inference"]["seed"]
                or name != "hybrid" and (profile["routing_mode"] != "off"
                    or profile["providers"] != [dict(name=name, model=models[name])])
                or name == "local" and any(profile[k] != ref[k] for k in
                    ("stack", "quantization", "num_ctx", "gguf_sha256"))):
            raise ValueError("Несопоставимые профили " + name)
        turns = []
        for r in results:
            route, trace = routes[r["id"]], r["trace_id"]
            provider = route["target"] if name == "hybrid" else name
            blocked = route["source"] == "blocked"
            if trace in seen or blocked != (r["llm_calls"] == 0) or (blocked and not r["ok"]):
                raise ValueError("Повтор хода или необоснованное отсутствие вызовов")
            seen.add(trace)
            calls = measured_calls(r, provider, models[provider])
            turns.append(dict(id=r["id"], track=route["track"], blocked=blocked,
                              trace_hash=hashlib.sha256(trace.encode()).hexdigest(),
                              outcome=r["outcome"], original=r["ok"], calls=calls))
        source = folders[name] / "metrics.json"
        count = sum(t["original"] for t in turns)
        profiles[name] = dict(run_id=m["run_id"], source=str(source.relative_to(ROOT)),
                              source_sha256=m["metrics_sha256"], original=count, accepted=count,
                              series="regular", turns=turns)
    data = dict(battery=hybrid["battery_version"], source_version=hybrid["source_version"],
                profiles=profiles)
    return dict(data, sha256=signature(data))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for key in (*PROFILES, "output"):
        parser.add_argument("--" + key, type=Path)
    args = parser.parse_args()
    if any(vars(args).values()):
        if not all(vars(args).values()):
            parser.error("Нужны --cloud, --local, --hybrid и новый --output")
        sample = build_regular(vars(args))
        with args.output.open("x", encoding="utf-8") as f:
            json.dump(sample, f, ensure_ascii=False, indent=2)
            f.write("\n")
    else:
        sample = build()
        SNAPSHOT.write_text(json.dumps(sample, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(args.output or SNAPSHOT.name, sample["sha256"])
