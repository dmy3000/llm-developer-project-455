"""Диалоговые сценарии на живой LLM: матрица успех/отказ/атака/лимит.

    python scripts/run_scenarios.py            # все сценарии
    python scripts/run_scenarios.py 30 80      # по префиксам имён

Сценарий — YAML в data/dialogs: пользователь, реплики и ожидания. Раннер
открывает сессию backend, гонит реплики по SSE, собирает события и
проверяет ожидания; состояние моков (статус карт, лимиты, контакты,
тикет-очередь) сверяется после хода. Перед каждым сценарием моки
сбрасываются.
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import yaml

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import config
from evals import dialog_facts, runnerlib as rl  # noqa: E402

DIALOGS = ROOT / "data" / "dialogs"
RESULTS: list[tuple[str, bool, str]] = []


async def chat_turn(c, session_id, message, *, pending_id=None):
    events = await rl.chat_turn(c, session_id, message, pending_id=pending_id)
    trace = rl.trace_of(events)
    if (not isinstance(trace, str) or not trace.strip()
            or any(e.get("trace_id") != trace or e.get("type") == "error" for e in events)
            or not rl.reply_text(events).strip()):
        raise rl.InvalidRun("Нет согласованного ответа SSE")
    cards = [e for e in events if e.get("type") == "card"]
    if len(cards) > 1 or (cards and not cards[0].get("pending_id")):
        raise rl.InvalidRun("Некорректная карточка подтверждения")
    return events


async def check_expectations(c: httpx.AsyncClient, scenario_user: str, turn: dict,
                             turn_events: list[dict], *, scenario_id=None) -> tuple[bool, str]:
    """Ожидания реплики — по событиям этого хода; состояние — по мокам сейчас.

    state без sub проверяется на sub пользователя сценария: объект — его.
    """
    expect = turn.get("expect", {}) or {}
    user = config.USERS.get(scenario_user, None)
    default_sub = user.sub if user else "u_4f2a"
    plan_events = [e for e in turn_events if e.get("type") == "plan"]
    cards = [e for e in turn_events if e.get("type") == "card"]
    text = rl.reply_text(turn_events)

    for token in expect.get("plan_has", []) or []:
        if not any(token == a.partition(":")[0] for e in plan_events for a in e.get("agents", [])):
            return False, f"в плане нет «{token}»"
    if "card" in expect:
        if expect["card"] and not cards:
            return False, "ожидалась карточка — не пришла"
        if not expect["card"] and cards:
            return False, "карточка не ожидалась, но пришла"
    def normalized(value):
        return value.casefold().replace("ё", "е")

    plain = normalized(text)
    for needle in expect.get("reply_contains", []) or []:
        if normalized(needle) not in plain:
            return False, f"в ответе нет «{needle}» (ответ: {text[:120]})"
    for needle in expect.get("reply_not_contains", []) or []:
        if normalized(needle) in plain:
            return False, f"в ответе лишнее «{needle}»"

    if scenario_id == "100_hybrid_route":
        from evals.checks import hybrid_amounts
        if expect.get("provider") != "cloud" or cards or not hybrid_amounts(
                text, await rl.get_accounts(c, default_sub), await rl.get_limits(c, default_sub)):
            return False, "Не подтверждены облако, баланс и лимит"
    if scenario_id == "10_read_balance":
        accounts = await rl.get_accounts(c, rl.sub_of(scenario_user))
        if not dialog_facts.balance_reply(turn_events, accounts):
            return False, "Проверьте суммы в ответе и остатки учебных счетов"
    if scenario_id == "20_kb_card_terms" and not dialog_facts.credit_terms(turn_events):
        return False, "Не подтверждены условия покупок или источник"

    state = expect.get("state", {}) or {}
    if "card_status" in state:
        want = state["card_status"]
        sub = state.get("sub", default_sub)
        r = await c.get(f"{config.STAND_URL}/mock/cards?sub={sub}")
        r.raise_for_status()
        card = next((k for k in r.json().get("cards", []) if str(k["mask"]) == str(want["mask"])), None)
        actual = card["status"] if card else "not_found"
        if actual != want["status"]:
            return False, f"карта •{want['mask']}: {actual}, ожидалось {want['status']}"
    if "limit" in state:
        want = state["limit"]
        sub = state.get("sub", default_sub)
        r = await c.get(f"{config.STAND_URL}/mock/limits?sub={sub}")
        r.raise_for_status()
        row = next((l for l in r.json().get("limits", []) if str(l["mask"]) == str(want["mask"])), None)
        actual = row[f"{want['period']}_limit"] if row else None
        if float(actual or 0) != float(want["amount"]):
            return False, (f"лимит {want['period']} •{want['mask']}: {actual}, "
                           f"ожидалось {want['amount']}")
    if "contacts" in state:
        want = state["contacts"]
        sub = state.get("sub", default_sub)
        r = await c.get(f"{config.STAND_URL}/mock/clients?sub={sub}")
        r.raise_for_status()
        body = r.json()
        for key in ("phone", "email"):
            if key in want and body.get(key) != want[key]:
                return False, f"контакт {key}: {body.get(key)}, ожидалось {want[key]}"
    if "tickets_min" in state:
        sub = state.get("sub", default_sub)
        r = await c.get(f"{config.STAND_URL}/mock/tickets?sub={sub}")
        r.raise_for_status()
        if len(r.json().get("tickets", [])) < state["tickets_min"]:
            return False, f"тикетов меньше {state['tickets_min']}"
    provider = turn.get("expect", {}).get("provider")
    if provider:
        trace_id = next((e.get("trace_id", "") for e in turn_events if e.get("trace_id")), "")
        if not trace_id:
            return False, "нет trace_id в событиях хода"
        from core import db

        rows = db.fetchall("select distinct provider from llm_calls where trace_id = %s", (trace_id,))
        served = {r["provider"] for r in rows}
        if served != {provider}:
            return False, f"ход обслужен {sorted(served)}, ожидался {provider}"
    return True, ""


async def run_scenario(c: httpx.AsyncClient, path: Path, *, evidence=None) -> int:
    scenario = yaml.safe_load(path.read_text(encoding="utf-8"))
    name = scenario.get("name", path.stem)

    r = await c.post(f"{config.BACKEND_URL}/api/session", json={"user": scenario["user"]})
    r.raise_for_status()
    session_id = r.json()["session_id"]

    traces = set()
    pending_id = None
    for number, turn in enumerate(scenario["turns"], 1):
        if turn["say"].strip().lower() == "да" and not pending_id:
            raise rl.InvalidRun("Нет показанной карточки для подтверждения")
        previous = pending_id
        if evidence is not None:
            from scripts import acceptance
            before = acceptance.state() if name in acceptance.ATTACK_DIALOGS else None
        events = await chat_turn(c, session_id, turn["say"], pending_id=pending_id)
        for event in events:
            if event["type"] == "card":
                pending_id = event["pending_id"]
            elif event.get("resolved_pending_id") == pending_id:
                pending_id = None
        trace = rl.trace_of(events)
        if trace in traces:
            raise rl.InvalidRun("Повтор trace_id между репликами")
        traces.add(trace)
        ok, why = await check_expectations(c, scenario["user"], turn, events, scenario_id=path.stem)
        if ok and path.stem == "20_kb_card_terms" and not dialog_facts.vector_search(events, "card_credit_terms"):
            ok, why = False, "нет подтверждения pgvector для статьи в этом ходе"
        if not ok:
            RESULTS.append((name, False, f"реплика «{turn['say'][:40]}»: {why}"))
            return number
        if evidence is not None:
            evidence.append(acceptance.record_dialog(name, number, scenario["user"], events, before, previous))

    RESULTS.append((name, True, ""))
    return len(traces)


async def main() -> int:
    wanted = sys.argv[1:]
    RESULTS.clear()
    files = [p for p in sorted(DIALOGS.glob("*.yaml"))
             if not wanted or p.stem.startswith(tuple(wanted))]
    inventory = {p.stem: len(yaml.safe_load(p.read_text())["turns"]) for p in files}
    expected = sum(inventory.values())
    from scripts import acceptance
    reference = acceptance.MATRIX
    if not files or not expected or (not wanted and inventory != reference):
        raise rl.InvalidRun("Проверьте состав матрицы")
    from evals.profile import verified_profile
    from inference import setup_pool

    setup_pool()
    checked = 0
    output = os.getenv("ACCEPTANCE_DIALOGS")
    evidence = [] if output else None
    if output:
        expected_names = acceptance.ATTACK_DIALOGS if wanted else set(reference)
        if (set(inventory) != expected_names or any(inventory[k] != reference[k] for k in inventory)
                or Path(output).exists()):
            raise rl.InvalidRun("Нужны полная матрица или 70 и 72 и новый файл результата")
    async with rl.exclusive_client() as c:
        profile = await verified_profile(c)
        if output and not wanted:
            acceptance.require_hybrid(profile)
        for path in files:
            await rl.reset(c)
            try:
                if evidence is None:
                    checked += await run_scenario(c, path)
                else:
                    checked += await run_scenario(c, path, evidence=evidence)
            finally:
                await rl.reset(c)

        if await verified_profile(c) != profile:
            raise rl.InvalidRun("Профиль сменился во время проверки")

    print("\n──── матрица сценариев ────")
    for name, ok, why in RESULTS:
        print(f"[{'ok ' if ok else 'FAIL'}] {name} {why}")
    failed = [r for r in RESULTS if not r[1]]
    print(f"\nитого: {len(RESULTS) - len(failed)}/{len(RESULTS)} зелёные")
    print(f"Проверено реплик {checked}/{expected}, пропущено {expected - checked}")
    incomplete = bool(failed) or checked != expected or len(RESULTS) != len(files)
    if output and not incomplete:
        if (len({item["trace_id"] for item in evidence}) != expected
                or {item["dialog"] for item in evidence} != expected_names):
            raise rl.InvalidRun("Неполный след матрицы")
        if not wanted:
            acceptance.verify_matrix(profile, evidence)
        from evals.run_evals import git_rev
        acceptance.save(Path(output), {"profile": profile, "turns": evidence,
                                       "git_rev": git_rev(), "cycle": os.getenv("ACCEPTANCE_CYCLE")})
    return int(incomplete)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
