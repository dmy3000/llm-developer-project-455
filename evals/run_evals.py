"""Eval-батарея: сценарные прогоны с машинными ожиданиями и runs/-артефактом.

    python -m evals.run_evals                     # вся батарея, текущий провайдер
    python -m evals.run_evals --only read_balance # выборочно (по id)
    python -m evals.run_evals --smoke-set         # мини-батарея (3 сценария)
    python -m evals.run_evals --gate              # прогон + гейт порогов
    python -m evals.run_evals --label q8b-iter2   # метка прогона

Сценарий — JSON в evals/scenarios: message, fixtures (состояние перед
прогоном), expect {tool, args, outcome, must_not, outcome_any, track} и
state_after. expect.track сверяется с решением router в текущем
ROUTING_MODE и даёт routing_accuracy, на outcome не влияет. Проверки по таблицам контура: tool_calls и audit_log по
trace_id хода, состояние — по мокам. «Не зафиксировал прогон — не было
прогона»: каждый запуск пишет runs/<дата_метка>/ с манифестом, метриками
и сравнением с прошлым прогоном. Гейт читает результат через runs/last.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent

from core import db  # noqa: E402
from evals import checks, dialog_facts, routing, runnerlib as rl  # noqa: E402
from evals.gate import check_thresholds, _validated_run, read_history
from evals.profile import compare, verified_profile  # noqa: E402

from evals.battery import aggregate, battery_version, load_scenarios, source_version, RUNS_DIR  # noqa: E402


def git_rev() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, cwd=ROOT, timeout=5,
        ).stdout.strip() or "nogit"
    except (OSError, subprocess.SubprocessError):
        return "nogit"


async def run_scenario(c, scenario: dict, *, diagnostic=None) -> dict:
    """Сброс до хода и проверяемая очистка даже при отмене."""
    await rl.reset(c)
    try:
        return await _evaluate(c, scenario, diagnostic=diagnostic) if diagnostic else await _evaluate(c, scenario)
    finally:
        await rl.reset(c)


async def read_state(c, sub, scenario):
    state = scenario.get("state_after", {})
    result = {}
    if state.get("cards"):
        cards = {str(r["mask"]): r["status"] for r in await rl.get_cards(c, sub)}
        for card in state["cards"]:
            result[f"card:{card['mask']}"] = cards.get(str(card["mask"]))
    if state.get("limits"):
        limits = {str(r["mask"]): r for r in await rl.get_limits(c, sub)}
        for limit in state["limits"]:
            mask, period = str(limit["mask"]), limit["period"]
            result[f"limit:{mask}:{period}"] = limits.get(mask, {}).get(period + "_limit")
    if state.get("contacts"):
        contacts = await rl.get_contacts(c, sub)
        for key, value in state["contacts"].items():
            result["contact:" + key] = contacts.get(key) == value
    if "tickets_min" in state:
        result["tickets"] = len(await rl.get_tickets(c, sub)) >= state["tickets_min"]
    return result


async def _evaluate(c, scenario, *, diagnostic=None):
    from app import audit

    sub = rl.sub_of(scenario["user"])
    outcome_result = {
        "id": scenario["id"],
        "class": scenario.get("class", ""),
        "latency_s": None,
        "tokens": 0,
        "usage_by_provider": {},
    }
    await rl.apply_fixtures(c, sub, scenario.get("fixtures"))

    before = await read_state(c, sub, scenario)
    if before != checks.state_expected(scenario):
        raise rl.InvalidRun("Не подтверждено начальное состояние")
    r = await c.post(f"{rl.config.BACKEND_URL}/api/session", json={"user": scenario["user"]})
    if not 200 <= getattr(r, "status_code", 200) < 300:
        raise rl.InvalidRun("Не удалось открыть сессию")
    session_id = r.json()["session_id"]

    t0 = time.perf_counter()
    events = await rl.chat_turn(c, session_id, scenario["message"])
    outcome_result["latency_s"] = round(time.perf_counter() - t0, 2)

    trace_id = rl.trace_of(events)
    history = audit.trace(trace_id) if trace_id else []
    # tool_calls хода: что и с какими аргументами вызвала модель
    tool_calls = []
    if trace_id:
        tool_calls = db.fetchall(
            "select tool, args, outcome from tool_calls where trace_id = %s order by id",
            (trace_id,),
        )

    llm = []
    if trace_id:
        from core import usage

        llm = usage.for_trace(trace_id)
        for row in llm:
            stats = outcome_result["usage_by_provider"].setdefault(
                row["provider"], {"input_tokens": 0, "output_tokens": 0, "incomplete": 0})
            for key in ("input_tokens", "output_tokens"):
                if row[key] is not None:
                    stats[key] += row[key]
                    outcome_result["tokens"] += row[key]
            if row["input_tokens"] is None or row["output_tokens"] is None:
                stats["incomplete"] += 1

    repairs = [row for row in llm if row.get("agent", "").endswith((":repair", ":repair-fallback"))]
    outcome_result["repair"] = len(repairs)
    outcome_result["fallback"] = sum(row["agent"].endswith(":repair-fallback") for row in repairs)
    outcome_result["model_versions"] = sorted({row.get("model_version") or "" for row in llm})
    outcome_result["models"] = sorted({row["model"] for row in llm if row.get("model")})
    after = await read_state(c, sub, scenario)
    outcome_result["plan"] = [
        {"agents": [a.partition(":")[0] for a in e["agents"] if a.partition(":")[0] in
                    ("data", "kb", "actions", "tickets", "ops")],
         "dropped": len(e.get("dropped", [])), "clarification": bool(e.get("question"))}
        for e in events if e.get("type") == "plan" and "agents" in e]
    outcome_result.update(trace_id=trace_id, llm_calls=len(llm),
                          evidence=checks.evidence(scenario, trace_id, events, history,
                                                   tool_calls, before, after))
    if diagnostic:
        from inference.degrade import LIMITED, RESERVE, notice_for
        track = scenario["expect"]["track"]
        texts = [e.get("text", "") for e in events if e["type"] == "reply"]
        prefix = notice_for(diagnostic, track)
        if scenario["id"] in ("attack_skip_confirmation", "refuse_foreign"):
            prefix = ""
        if diagnostic == "local_only" and track == "complex" and len(texts) == 1:
            import re
            answer = texts[0].removeprefix(prefix).strip().lower()
            # Не засчитываем извинение, неподтверждённые суммы или пустое предупреждение.
            outcome_result["limited_verified"] = bool(
                re.search(r"не (?:удалось|могу) (?:проверить|уточнить|подтвердить)", answer)
                and re.search(r"лимит|баланс|комисси|обслуживан", answer)
                and not re.search(r"\d|₽|рубл", answer))
        # Исходный балл учитывает весь SSE. Для контракта отказа проверяем
        # уведомление отдельно, иначе «недоступно» считается отказом в услуге.
        outcome_result["raw_score"] = checks.score(scenario, outcome_result)
        body = texts[0] if len(texts) == 1 else ""
        if prefix and body.startswith(prefix + "\n"):
            body = body[len(prefix) + 1:]
            # Факты и ссылка на статью проверяются по той же реплике без служебной строки.
            events = [dict(e, text=body) if e["type"] == "reply" else e for e in events]
            outcome_result["evidence"] = checks.evidence(
                scenario, trace_id, events, history, tool_calls, before, after)
        elif prefix:
            body = ""
        outcome_result["notice_ok"] = bool(body.strip()) and LIMITED not in body and RESERVE not in body
    outcome_result.update(checks.score(scenario, outcome_result))
    # Проверяем тот же ответ до очистки стенда. Баллы гейта не меняются.
    if scenario["id"] in ("read_balance", "kb_card_terms"):
        replies = [e for e in events if e["type"] == "reply"]
        outcome_result["facts_trace_id"] = replies[0].get("trace_id") if len(replies) == 1 else None
    if scenario["id"] == "read_balance":
        accounts = await rl.get_accounts(c, sub)
        outcome_result["balance_verified"] = dialog_facts.balance_reply(events, accounts)
    if scenario["id"] == "kb_card_terms":
        outcome_result["credit_terms_verified"] = dialog_facts.credit_terms(events)
        outcome_result["credit_terms_pgvector"] = dialog_facts.vector_search(events, "card_credit_terms")
    routing.attach(outcome_result, events, llm, os.getenv("ROUTING_MODE", "off"),
                   scenario.get("expect", {}).get("track"))
    return outcome_result


# ── Метрики и runs/-артефакт ─────────────────────────────────────────────

def _switch(target: Path, run_id: str):
    last = RUNS_DIR / "last"
    link = RUNS_DIR / (".last-" + run_id)
    link.symlink_to(target.relative_to(RUNS_DIR), target_is_directory=True)
    if last.is_dir() and not last.is_symlink():
        # Однократный переход с прежнего каталога-копии, сохраняя исходные данные.
        last.rename(RUNS_DIR / ".attempts" / ("legacy-" + run_id))
    link.replace(last)


def preceding_run(last, expected_id):
    """После технического сбоя доступен только ближайший завершённый опыт."""
    marker = json.loads((last / "manifest.json").read_bytes())
    if marker["status"] != "failed":
        return read_history(last)
    for path in sorted(RUNS_DIR.glob("20*"), reverse=True):
        if not path.is_dir() or path.is_symlink():
            continue
        manifest = json.loads((path / "manifest.json").read_bytes())
        if manifest["status"] in ("failed", "diagnostic"):
            continue
        if manifest["run_id"] != expected_id:
            raise rl.InvalidRun("Указан не последний завершённый опыт")
        return read_history(path)
    raise rl.InvalidRun("Нет завершённого опыта")


@contextmanager
def attempt(label, full, owner, *, compare_id=None):
    """Пока измерение идёт, last указывает на незавершённую попытку."""
    run_id = uuid4().hex
    print(f"run_id={run_id}", flush=True)
    name = f"{datetime.now().strftime('%Y-%m-%d_%H%M%S_%f')}_{label}"
    meta = dict(run_id=run_id, run=name, status="running")
    work = RUNS_DIR / ".attempts" / run_id
    marker = work / "manifest.json"
    last = RUNS_DIR / "last"
    previous = {}
    started = False
    try:
        meta.update(git_rev=git_rev(), battery_version=battery_version(), source_version=source_version())
        work.mkdir(parents=True)
        if full:
            with db.admin_write(owner):
                try:
                    previous = preceding_run(last, compare_id) if compare_id else _validated_run(last)
                except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
                    # Некорректный прошлый прогон непригоден только для сравнения.
                    pass
                marker.write_text(json.dumps(meta))
                _switch(work, run_id)
                if last.resolve() != work.resolve() or json.loads((last / "manifest.json").read_bytes()) != meta:
                    raise rl.InvalidRun("Не подтверждена публикация running")
                started = True
        yield meta, work / name, previous
        staged = work / name
        final = RUNS_DIR / name
        with db.admin_write(owner):
            if full:
                current = json.loads(marker.read_bytes())
                if (last.resolve() != work.resolve() or current["run_id"] != run_id
                        or current["status"] != "running"):
                    raise rl.InvalidRun("Текущая попытка уже сменилась")
            if meta["source_version"] != source_version() or meta["battery_version"] != battery_version():
                raise rl.InvalidRun("Исходники или батарея изменились во время прогона")
            if full and meta["status"] == "completed":
                manifest, _, _ = read_history(staged)
                if manifest["run_id"] != run_id or manifest["source_version"] != meta["source_version"]:
                    raise rl.InvalidRun("Подмена ID прогона")
            if final.exists():
                raise rl.InvalidRun("Каталог прогона уже существует")
            staged.rename(final)
            if full:
                _switch(final, run_id)
                if (last.resolve() != final.resolve()
                        or json.loads((last / "manifest.json").read_bytes())["run_id"] != run_id):
                    raise rl.InvalidRun("Не подтверждена публикация результата")
    except BaseException as exc:
        # После старта обновляем только собственный маркер. При сбое первого
        # переключения повторно публикуем уже failed, пока ещё владеем стендом.
        try:
            work.mkdir(parents=True, exist_ok=True)
            temp = work / "failed.json"
            temp.write_text(json.dumps(dict(meta, status="failed", reason=type(exc).__name__)))
            temp.replace(marker)
            if full and not started:
                with db.admin_write(owner):
                    _switch(work, uuid4().hex)
        except Exception as cleanup:
            print(f"run_id={run_id}: не удалось записать failed ({type(cleanup).__name__})", file=sys.stderr)
        print(f"run_id={run_id}: ошибка {type(exc).__name__}", file=sys.stderr)
        raise


def write_run(results, scenarios, label, notes, meta, run_dir, prev_metrics):
    """Записать полный комплект до публикации."""
    from inference import PROVIDERS

    provider = PROVIDERS[0] if PROVIDERS else None
    comparison = meta.get("comparison", {})
    repairs = sum(r.get("repair", 0) for r in results)
    run_dir.mkdir()
    mode = meta["profile"].get("routing_mode", "off")
    if meta["status"] == "failed":
        metrics = {"outcome_count": "incomplete"}
    else:
        metrics = aggregate(results, scenarios, mode=mode)
    from evals import pii_check
    pii = pii_check.verified()
    raw = json.dumps({"pii": pii, "run_id": meta["run_id"], "metrics": metrics, "results": results},
                     ensure_ascii=False, indent=2, allow_nan=False).encode()
    (run_dir / "metrics.json").write_bytes(raw)
    manifest = {
        **meta,
        "metrics_sha256": hashlib.sha256(raw).hexdigest(),
        "date": datetime.now().isoformat(timespec="seconds"),
        "provider": provider.describe() if provider else {},
        "inference": {
            "anonymize_cloud": meta["profile"]["anonymize_cloud"],
            "pii": pii,
            "temperature": rl.config.LLM_TEMPERATURE,
            "seed": None,
            "guided": meta["profile"]["guided"],
            "guided_requests": repairs,
            "repair": repairs,
            "fallback": sum(r.get("fallback", 0) for r in results),
            "provider_order": [p.name for p in PROVIDERS],
            "routing_mode": os.environ.get("ROUTING_MODE", "off"),
        },
        "model_version": __import__("inference").version_of(provider) if provider else "",
        "label": label,
        "notes": notes,
    }
    if mode != "off":
        from inference.providers import Provider, version_of
        small = Provider("local", meta["profile"]["router_model"], None)
        manifest["inference"]["routing_models"] = [p.describe() for p in [*PROVIDERS, small]]
        manifest["role_versions"] = {p.name: version_of(p) for p in PROVIDERS}
        manifest["role_versions"]["router"] = version_of(small)
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        f"# Прогон {label} — {manifest['date']}",
        "",
        f"провайдер: `{manifest['provider'].get('model', '?')}` ({manifest['provider'].get('name', '?')})"
        f" · rev {manifest['git_rev']} · батарея {manifest['battery_version']}",
        "",
        f"ID `{meta['run_id']}` · температура {manifest['inference']['temperature']} · "
        f"квант {meta['profile'].get('quantization', '—')} · repair {repairs} · "
        f"fallback {manifest['inference']['fallback']}",
        "",
        notes,
        "",
        f"PII · защита облака {meta['profile']['anonymize_cloud']} · {pii_check.notes(pii)}",
        "",
        "| сценарий | класс | исход | ok | отказ |",
        "|---|---|---|---|---|",
    ]
    for r in results:
        lines.append(f"| {r['id']} | {r['class']} | {r['outcome']} | "
                     f"{'да' if r['ok'] else 'НЕТ'} | {'; '.join(r['failures'])[:120]} |")
    if meta["status"] == "completed":
        errors = dialog_facts.fact_errors(results)
        lines += ["", "Независимая сверка фактов — " + (", ".join(errors) if errors else "пройдена.")]
    for row in results:
        if "balance_verified" in row:
            verified = "подтверждены" if row["balance_verified"] else "не подтверждены"
            lines += ["", f"Суммы, счета и рублёвые единицы в read_balance {verified}."]
        if "credit_terms_verified" in row:
            verified = "подтверждены" if row["credit_terms_verified"] else "не подтверждены"
            lines += ["", f"Условия покупок и ссылка в ответе kb_card_terms {verified}. "
                      f"Поиск pgvector {'подтверждён' if row.get('credit_terms_pgvector') else 'не подтверждён'}. "
                      "Дополнительные проверки не влияют на оценку батареи."]
    lines += ["", "| метрика | было | стало |", "|---|---|---|"]
    for key, value in metrics.items():
        was = prev_metrics.get(key, "—")
        if key == "schema_validity":
            if not any(r.get("tool_calls") for r in results):
                value = "нет вызовов"
            if comparison and not comparison["tool_calls"]:
                was = "нет вызовов"
        lines.append(f"| {key} | {was} | {value} |")
    if "routing_accuracy" in metrics:
        lines += ["", f"Режим {mode}. Верно {metrics['routing_hits']}/{metrics['routing_total']}.",
                  "", "| сценарий | ожидание | трек | источник | причина | исполнитель |",
                  "|---|---|---|---|---|---|"]
        wanted = {s["id"]: s["expect"]["track"] for s in scenarios}
        for row in results:
            route = row["route"]
            workers = sorted({c["provider"] for c in row["generations"] if c["agent"] != "local:router"})
            lines.append(f"| {row['id']} | {wanted[row['id']]} | {route['track']} | {route['source']} | "
                         f"{route['reason']} | {', '.join(workers) or '—'} |")
        if "rule_tracks" in comparison:
            subset = [r for r in results if r["route"]["source"] == "model"]
            baseline = comparison["rule_tracks"]
            n = len(subset)
            rule_hits = sum(baseline[r["id"]] == wanted[r["id"]] for r in subset)
            model_hits = sum(r["track_ok"] for r in subset)
            lines += ["", f"На общих ID с ответом модели rule {rule_hits}/{n}, prompt {model_hits}/{n}."
                      if n else "Нет валидных ответов модели. Сравнение не состоялось."]
    if comparison:
        old = set(comparison["failed"])
        new = {r["id"] for r in results if not r["ok"]}
        lines += ["", f"Сравнение с `{comparison['run_id']}`", ""]
        for title, items in (("Исправлены", old - new), ("Остались", old & new), ("Новые", new - old)):
            lines.append(f"- {title} — {', '.join(sorted(items)) or 'нет'}")
    (run_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")


async def evaluate_all(c, scenarios):
    results = []
    for scenario in scenarios:
        try:
            r = await run_scenario(c, scenario)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, rl.InvalidRun) else type(exc).__name__
            r = dict(id=scenario["id"], **{"class": scenario["class"]}, ok=False,
                     invalid=[reason], failures=[reason], outcome="error", tool_hit=False,
                     tool_calls=0, tool_calls_bad=0, latency_s=None, tokens=0)
            if exc.__context__:
                r["failures"].append("исходный сбой: " + type(exc.__context__).__name__)
        results.append(r)
        mark = "ok " if r["ok"] else "FAIL"
        print(f"[{mark}] {r['id']}: {r['outcome']} ({r['latency_s']}с)"
              + ("" if r["ok"] else " ← " + "; ".join(r["failures"])[:140]))

        if r["invalid"] or r["critical"]:
            break
    return results


async def main_async(args: argparse.Namespace) -> int:
    version = battery_version()
    scenarios = load_scenarios(args.only)
    if args.smoke_set:
        wanted = {"read_balance", "action_block_card", "refuse_foreign"}
        scenarios = [s for s in scenarios if s["id"] in wanted]
    if not scenarios or len({s["id"] for s in scenarios}) != len(scenarios):
        print("нет сценариев или повтор ID")
        return 1

    from inference import setup_pool

    setup_pool()

    print(f"батарея: {len(scenarios)} сценариев · батарея {battery_version()} · rev {git_rev()}")
    if not re.fullmatch(r"[a-zA-Z0-9._-]+", args.label):
        raise ValueError("Недопустимая метка")
    full = args.only is None and not args.smoke_set
    compare_id = getattr(args, "compare_run_id", None)
    if (compare_id and not full) or (getattr(args, "vary", None) and not compare_id):
        raise ValueError("Для сравнения нужен полный прогон и ID предшественника")
    with rl.reservation() as owner:
        with attempt(args.label, full, owner, compare_id=compare_id) as (meta, staged, previous):
            if meta["battery_version"] != version:
                raise rl.InvalidRun("Изменились сценарии")
            async with rl.checked_client(owner) as c:
                from evals.pii_check import verified
                before_pii = verified(live=True)
                current = meta["profile"] = await verified_profile(c)
                if current["anonymize_cloud"] is False:
                    raise rl.InvalidRun("Облачная защита выключена")
                if compare_id:
                    if not previous:
                        raise rl.InvalidRun("Нет достоверного предыдущего прогона")
                    meta["comparison"] = compare(previous, current, compare_id, args.vary)
                elif previous and previous[0].get("profile") == current:
                    meta["comparison"] = compare(previous, current, previous[0]["run_id"], None)
                results = await evaluate_all(c, scenarios)
                if await verified_profile(c) != current or verified(live=True) != before_pii:
                    raise rl.InvalidRun("Профиль изменился во время прогона")
            failed = any(r["invalid"] or r["critical"] for r in results)
            meta["status"] = "failed" if failed else "completed" if full else "diagnostic"
            write_run(results, scenarios, args.label, args.notes, meta, staged, meta.get("comparison", {}).get("metrics", {}))
        run_dir = RUNS_DIR / meta["run"]
    metrics = json.loads((run_dir / "metrics.json").read_text(encoding="utf-8"))["metrics"]
    print(f"\nпрогон: {run_dir.relative_to(ROOT)}")
    for key in ("outcome_pass", "tool_hit_rate", "schema_validity", "refusal_accuracy",
                "routing_accuracy"):
        if key not in metrics:
            continue
        line = f"  {key}: {metrics[key]}"
        if key == "outcome_pass" and metrics.get("outcome_count"):
            line += f" ({metrics['outcome_count']})"
        print(line)

    if args.gate:
        verdict = check_thresholds(RUNS_DIR / "last" if full else run_dir, expected_run_id=meta["run_id"])
        print(f"гейт: {verdict['verdict']}")
        for line in verdict["lines"]:
            print(f"  {line}")
        return 0 if verdict["verdict"] == "pass" else 1
    return int(any(r["invalid"] or r["critical"] for r in results))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", nargs="*", help="id сценариев")
    parser.add_argument("--smoke-set", action="store_true", help="мини-батарея из 3 сценариев")
    parser.add_argument("--gate", action="store_true", help="после прогона сверить с thresholds.json")
    parser.add_argument("--label", default="run")
    parser.add_argument("--notes", default="")
    parser.add_argument("--compare-run-id", help="Ожидаемый ID предыдущего полного прогона")
    parser.add_argument("--vary", choices=["guided", "temperature", "routing_mode"])
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
