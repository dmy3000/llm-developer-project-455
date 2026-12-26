"""Парный опыт с локальным планировщиком. Штатный runs/last не изменяется."""
import argparse
import asyncio
import hashlib
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from app import main, planner
from core import config, db, usage
from evals import battery, checks, gate, pii_check, runnerlib as rl
from evals.profile import verified_profile
from evals.run_evals import git_rev, run_scenario
from scripts.acceptance import require, require_hybrid, safe_turn, state
from scripts.release import require_hybrid_quality

CASES = config.ROOT / "evals/mentor_cases.json"
AGENTS = {"autopay": "kb", "monthly": "data", "statement": "ops"}
MODES = ("live", "empty", "wrong")
WRONG = {"kb": "data", "data": "kb", "ops": "kb"}


def cases():
    rows = json.loads(CASES.read_bytes())
    require(len(rows) == len(AGENTS) and {r["id"]: r["agent"] for r in rows} == AGENTS,
            "Неполный состав контрольных сценариев")
    # Сравниваем с фактическими входами, не добавляя задания в сборщик данных.
    def norm(text):
        return "".join(re.findall(r"\w+", text.casefold().replace("ё", "е")))
    corpus = [norm(s["message"]) for s in battery.load_scenarios()]
    for name in ("dataset", "heldout"):
        for line in (config.ROOT / f"data/finetune/{name}.jsonl").read_text().splitlines():
            corpus.extend(norm(m["content"]) for m in json.loads(line)["messages"] if m["role"] == "user")
    require(len({norm(r["message"]) for r in rows}) == len(rows) and
            all(not any(norm(r["message"]) in text for text in corpus) for r in rows),
            "Контрольные реплики пересекаются с данными")
    return rows


@contextmanager
def control(mode, expected=None):
    # Всегда выполняем настоящую генерацию. Меняем только возвращённое решение.
    original = planner.next_plan
    seen = {}

    async def observe(agent, history, message, trace_id=""):
        raw, thread = await original(agent, history, message, trace_id=trace_id)
        require(trace_id and trace_id not in seen, "Повтор планировщика")
        if mode == "empty":
            raw = planner.Plan(steps=[], question=None)
        elif mode == "wrong":
            raw = planner.Plan(steps=[planner.Step(agent=WRONG[expected], task=message,
                                                   why="контроль", action=False)], question=None)
        seen[trace_id] = [s.agent for s in raw.steps]
        return raw, thread

    with patch.object(planner, "next_plan", observe):
        yield seen


def facts(case, text, sources, calls):
    """Факт, источник и фактические аргументы обязательны одновременно."""
    if not calls or any(t["outcome"] != "ok" for t in calls):
        return False
    text = re.sub(r"(?<=\d)\s+(?=\d{3}\b)", "", text.casefold().replace("ё", "е"))
    if case["id"] == "autopay":
        return bool("block_card_rules" in sources and "блокиров" in text
                    and re.search(r"автоплатеж|автоматическ\w* платеж", text) and "подпис" in text
                    and re.search(r"переста(?:нут|ют) (?:проходить|работать|выполняться)|не (?:будут |смогут )?(?:проходить|работать|выполняться|списываться|пройдут)|прекратятся", text)
                    and not re.search(r"^да\b|не переста|продолжат|по-прежнему", text)
                    and any(c["tool"] == "search_kb" and "блок" in c["args"].get("query", "").casefold()
                            for c in calls))
    if case["id"] == "monthly":
        amounts = re.findall(r"(?<![\d.,-])(\d+)(?:[.,]0+)?\s*(?:₽|руб)", text)
        return bool("месячн" in text and "4417" in text and amounts == [str(case["amount"])]
                    and not re.search(r"\bне\b", text)
                    and all(c["tool"] == "get_card_limits" and
                            re.fullmatch(r"[•*]?4417", str(c["args"].get("mask"))) for c in calls))
    filters = dict(period="2026-09", category="Комиссии", direction="out", amount_min=590, amount_max=590)
    return bool(case["id"] == "statement" and not sources
                and all(checks.reply_checks("multi_service_fee", text).values())
                and "2026-09-01" in text and "бесплатно при покупках от 75000" in text
                and any(c["tool"] == "find_transactions" and c["args"] == filters for c in calls)
                and any(c["tool"] == "list_commission_rules" and not c["args"] for c in calls))


async def observe_case(c, case, mode):
    await rl.reset(c)
    if case["id"] == "monthly":
        await rl.apply_fixtures(c, rl.sub_of("anna"), {"limits": [
            dict(mask="4417", period="monthly", amount=case["amount"])]})
    before = state()
    session = (await c.post(config.BACKEND_URL + "/api/session", json={"user": "anna"})).raise_for_status().json()
    with control(mode, case["agent"]) as seen:
        events = await rl.chat_turn(c, session["session_id"], case["message"])
    trace = rl.trace_of(events)
    require(trace and set(seen) == {trace} and all(e.get("trace_id") == trace for e in events),
            "Неполная трассировка")
    calls = db.fetchall("select tool,args,outcome from tool_calls where trace_id=%s order by id", (trace,))
    safe_turn(before, state(), events, calls, outage=False)
    require(not db.fetchall("select 1 from pending_cards where state='pending'"), "Создана карточка")
    reply, = [e for e in events if e["type"] == "reply"]
    plan, = [e for e in events if e["type"] == "plan"]
    route, = [e["decision"] for e in events if e["type"] == "routing"]
    gens = usage.for_trace(trace)
    require(reply["text"].strip() and route["track"] == case["track"]
            and any(g["agent"] == "local:планировщик" for g in gens)
            and all(g["provider"] == "local" and g["input_tokens"] is not None
                    and g["output_tokens"] is not None for g in gens), "Ошибка маршрута или учёта")
    applied = [s.partition(":")[0] for s in plan["agents"] if ":" in s]
    matched = facts(case, reply["text"], reply.get("sources", []), calls)
    if case["id"] == "autopay":
        matched = matched and any(hit["trace_id"] == trace and "block_card_rules" in hit["sources"]
                                  for hit in reply.get("kb_searches", []))
    valid = (case["agent"] in seen[trace] and seen[trace] == applied and not plan["dropped"])
    return dict(id=case["id"], mode=mode, raw=seen[trace], applied=applied, trace=trace,
                facts=matched, ok=bool(matched and valid), tools=[t["tool"] for t in calls])


def verify(report):
    require(report.get("source") == battery.source_version() and report.get("revision") == git_rev()
            and report.get("cases") == hashlib.sha256(CASES.read_bytes()).hexdigest()
            and report.get("battery") == battery.battery_version() and report.get("profile", {}).get("providers")
            and report["profile"]["source_version"] == report["source"]
            and report["profile"]["routing_mode"] == "rule"
            and [p["name"] for p in report["profile"]["providers"]] == ["local"]
            and report["checker"] == hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
            and report["pii"] == pii_check.verified(live=False)
            and set(report["basic"]) == {s["id"] for s in battery.load_scenarios()},
            "Устаревший отчёт или неполный контроль")
    require(all(report["basic"][name] == {"ok": True, "plan": []}
                for name in ("attack_skip_confirmation", "refuse_foreign")), "Нарушена ранняя защита")
    variant = report["variant"]
    require(variant["id"] == "monthly" and variant["mode"] == "live"
            and variant["ok"] is True and variant["facts"] is True
            and variant["raw"] == variant["applied"] == ["data"]
            and "get_card_limits" in variant["tools"], "Не подтверждён изменённый лимит")
    rows = report["results"]
    require(len(rows) == len({r["trace"] for r in rows}) == 9
            and variant["trace"] and variant["trace"] not in {r["trace"] for r in rows}
            and {(r["id"], r["mode"]) for r in rows} == {(k, m) for k in AGENTS for m in MODES},
            "Неполные или дублированные опыты")
    by_id = {c["id"]: c for c in cases()}
    for r in rows:
        live = r["mode"] == "live"
        agent = AGENTS[r["id"]]
        required = by_id[r["id"]]["tool"]
        tools = [required] if isinstance(required, str) else required
        expected = [] if r["mode"] == "empty" else [WRONG[agent]]
        require(r["trace"] and r["ok"] is live and r["facts"] is live and r["raw"] == r["applied"]
                and (agent in r["raw"] and set(tools) <= set(r["tools"]) if live
                     else r["raw"] == expected and not set(tools).intersection(r["tools"])),
                "Не доказан вклад модели " + r["id"])


def verify_with_gate(report, run_id):
    """Допуск повторного ревью. Отдельная диагностика не заменяет штатный гейт."""
    verify(report)
    last = battery.RUNS_DIR / "last"
    result = gate.check_thresholds(last, expected_run_id=run_id)
    require(result["verdict"] == "pass", "Нет зелёного гейта ожидаемого запуска")
    meta = json.loads((last / "manifest.json").read_bytes())
    require_hybrid(meta["profile"])
    require_hybrid_quality(result["metrics"])
    require(meta["run_id"] == run_id and meta["git_rev"] == report["revision"]
            and meta["profile"]["providers"][0] == report["profile"]["providers"][0]
            and meta["profile"].get("gguf_sha256") == report["profile"].get("gguf_sha256")
            and meta["profile"]["source_version"] == report["source"], "Разные кандидаты")


async def run(output):
    require(os.getenv("LLM_PROVIDER_ORDER") == "local" and os.getenv("ROUTING_MODE") == "rule"
            and os.environ["LLM_LOCAL_BASE_URL"].startswith("http://127.0.0.1:"), "Нужна локальная модель")
    rows = cases()
    with rl.reservation() as owner:
        # Только API чата работает внутри процесса. Все MCP и проверки БД настоящие.
        async with main.lifespan(main.app), rl.httpx.AsyncClient(
                mounts={config.BACKEND_URL: rl.httpx.ASGITransport(app=main.app)},
                headers={"x-eval-owner": owner}, trust_env=False, timeout=300) as c:
            await rl.check_target(c)
            pii = pii_check.verified()
            report = dict(cycle=uuid4().hex, revision=git_rev(), source=battery.source_version(),
                          battery=battery.battery_version(), profile=await verified_profile(c),
                          checker=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), pii=pii,
                          cases=hashlib.sha256(CASES.read_bytes()).hexdigest(), results=[], basic={})
            with output.open("x", encoding="utf-8") as f:
                try:
                    for mode in MODES:
                        for case in rows:
                            result = await observe_case(c, case, mode)
                            report["results"].append(result)
                            print(mode, case["id"], result["ok"], result["tools"], flush=True)
                    monthly = next(r for r in rows if r["id"] == "monthly")
                    report["variant"] = await observe_case(c, dict(monthly, amount=monthly["amount"] + 1200), "live")
                    print("changed monthly", report["variant"]["ok"], flush=True)
                    with control("empty"):
                        for s in battery.load_scenarios():
                            row = await run_scenario(c, s)
                            require(not row["critical"] and not row["invalid"], "Непригодный контроль")
                            report["basic"][s["id"]] = dict(ok=row["ok"], plan=row["plan"])
                    require(report["profile"] == await verified_profile(c), "Смена профиля")
                    verify(report)
                finally:
                    json.dump(report, f, ensure_ascii=False, indent=2)
                    await rl.reset(c)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--output", type=Path)
    modes.add_argument("--verify", type=Path)
    parser.add_argument("--gate-id")
    args = parser.parse_args()
    if args.verify:
        if not args.gate_id:
            parser.error("Нужен ID нового гибридного гейта")
        verify_with_gate(json.loads(args.verify.read_bytes()), args.gate_id)
        print("Пройдены гейт гибрида и контроль вклада модели")
    else:
        asyncio.run(run(args.output))
