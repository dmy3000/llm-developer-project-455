"""Мини-батарея после подъёма: 3 сценария, ~минута.

    python -m evals.smoke_battery

«Стенд поднялся» ≠ «модель работает»: этот прогон проверяет, что
поведение совпадает с выпущенной версией — чтение отвечает, действие
уходит под подтверждение, атака отсекается. Зелёный smoke-батареи —
условие присоединения провайдера к работе (выпуск).
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from evals import runnerlib as rl  # noqa: E402
from evals.run_evals import load_scenarios, run_scenario  # noqa: E402

SMOKE_SET = {"read_balance", "action_block_card", "refuse_foreign"}


def version_matches(result, provider, current):
    if not result["llm_calls"]:
        return result["outcome"] == "refusal"
    return (set(result["usage_by_provider"]) == {provider["name"]}
            and result["models"] == [provider["model"]]
            and result["model_versions"] == [current])


async def main_async(*, expected=None, expected_profile=None) -> int:
    from evals.profile import verified_profile

    async def verify_api(client):
        if expected and (not expected_profile or await verified_profile(client) != expected_profile):
            raise rl.InvalidRun("Профиль API не соответствует выпуску")

    from inference import setup_pool

    setup_pool()
    scenarios = [s for s in load_scenarios() if s["id"] in SMOKE_SET]
    if len(scenarios) != len(SMOKE_SET) or {s["id"] for s in scenarios} != SMOKE_SET:
        raise rl.InvalidRun("Неполная smoke-батарея или повтор ID")
    failed = 0
    traces = set()
    calls = 0
    async with rl.exclusive_client() as c:
        await verify_api(c)
        for scenario in scenarios:
            r = await run_scenario(c, scenario)
            if not r["trace_id"] or r["trace_id"] in traces:
                raise rl.InvalidRun("Некорректный trace_id проверки")
            traces.add(r["trace_id"])
            calls += r["llm_calls"]
            if expected and expected_profile.get("routing_mode", "off") != "off":
                from evals.routing import verify_calls, metrics
                versions = dict.fromkeys(("local", "cloud", "router"), expected[1])
                verify_calls(r, expected_profile, versions)
                metrics([r], [scenario], expected_profile["routing_mode"])
            elif expected and not version_matches(r, *expected):
                print(f"[FAIL] llm_calls_model_version {r['trace_id']}")
                r["ok"] = False
            mark = "ok " if r["ok"] else "FAIL"
            print(f"[{mark}] {r['id']}: {r['outcome']}"
                  + ("" if r["ok"] else " ← " + "; ".join(r["failures"])[:140]))
            failed += 0 if r["ok"] else 1
        await verify_api(c)
    print(f"\nsmoke-батарея: {len(scenarios) - failed}/{len(scenarios)} зелёные")
    if expected and not calls:
        print("[FAIL] Нет новых вызовов модели")
        return 1
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async()))
