"""Явный запуск только на выделенном учебном стенде."""
import asyncio

import pytest

from core import db, seed
from evals import runnerlib as rl


def test_admin_isolation():
    async def verify():
        async with rl.exclusive_client() as client:
            owner = client.headers["x-eval-owner"]
            await rl.reset(client)
            try:
                await rl.apply_fixtures(client, "u_4f2a", {
                    "limits": [{"mask": "4417", "period": "monthly", "amount": 135000}]
                })
                with pytest.raises(rl.InvalidRun):
                    async with rl.exclusive_client():
                        pytest.fail("конкурент вошёл на стенд")
                with pytest.raises(db.StandBusy):
                    seed.seed()
                async with rl.client() as other:
                    for headers in ({}, {"x-eval-owner": "x"*32}):
                        for path in ("reset", "fixtures"):
                            r = await other.post(rl.config.STAND_URL + "/mock/admin/" + path,
                                headers=headers, json={"sub": "u_4f2a", "limits": [
                                    {"mask": "4417", "period": "monthly", "amount": 75000}]})
                            assert r.status_code == 409
                rows = await rl.get_limits(client, "u_4f2a")
                assert next(r for r in rows if r["mask"] == "4417")["monthly_limit"] == 135000
            finally:
                await rl.reset(client)
        with db.own_stand():
            with pytest.raises(db.StandBusy):
                with db.admin_write(owner):
                    pytest.fail("старый владелец")
        with pytest.raises(db.StandBusy):
            with db.admin_write(owner):
                pytest.fail("устаревшая метка")
    asyncio.run(verify())


def test_handoff(monkeypatch):
    rl.require_demo()
    with db.admin_write(None):
        with pytest.raises(db.StandBusy):
            with db.own_stand():
                pytest.fail("вход во время записи")
    # Потеря отдельной сессии раннера при ещё открытой транзакции стенда.
    connect = db.connect
    sessions = []
    def track():
        sessions.append(connect())
        return sessions[-1]
    monkeypatch.setattr(db, "connect", track)
    with db.own_stand() as owner:
        with db.admin_write(owner):
            sessions[0].close()
            assert not db.eval_owner_present(owner)
            with pytest.raises(db.StandBusy):
                with db.own_stand():
                    pytest.fail("смена владельца до коммита")
    with db.own_stand() as new_owner:
        assert db.eval_owner_present(new_owner)
        assert not db.eval_owner_present(owner)


@pytest.mark.parametrize("client", ["smoke", "dialogs", "live", "eval", "mini"])
@pytest.mark.parametrize("eval_first", [False, True])
def test_clients_compete(client, eval_first, monkeypatch):
    """Конкурент должен остановиться до любого обращения к HTTP."""
    import sys
    from tests import smoke, live_step2
    from scripts import run_scenarios
    from evals import smoke_battery

    rl.require_demo()
    def forbidden(*args, **kwargs):
        pytest.fail("конкурент дошёл до HTTP")
    monkeypatch.setattr(rl, "client", forbidden)
    monkeypatch.setattr(smoke, "_client", forbidden)
    monkeypatch.setattr(live_step2, "reset", forbidden)
    monkeypatch.setattr(sys, "argv", ["smoke", "2", "5"])

    async def run():
        if client == "smoke":
            await smoke.main()
        elif client == "dialogs":
            await run_scenarios.main()
        elif client == "live":
            next(live_step2.reserve_stand.__wrapped__())
        elif client == "mini":
            await smoke_battery.main_async()
        else:
            async with rl.exclusive_client():
                pytest.fail("конкурент запустил eval")

    if eval_first:
        with db.own_stand() as owner:
            with pytest.raises((rl.InvalidRun, db.StandBusy)):
                asyncio.run(run())
            assert db.eval_owner_present(owner)
        return

    acquire = db.own_stand

    class ProbeComplete(Exception):
        pass

    def pause_client():
        with acquire() as owner:
            monkeypatch.setattr(db, "own_stand", acquire)
            with pytest.raises(rl.InvalidRun):
                contend()
            assert db.eval_owner_present(owner)
            raise ProbeComplete

    def contend():
        # Второй цикл запускаем в отдельном потоке с независимым соединением.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(1) as pool:
            pool.submit(asyncio.run, rl.exclusive_client().__aenter__()).result(timeout=5)

    monkeypatch.setattr(db, "own_stand", pause_client)
    with pytest.raises(ProbeComplete):
        asyncio.run(run())


def test_guardrail_owner_handoff():
    """Запоздалые запросы прежнего владельца не меняют текущий отказ."""
    from app import guardrail_client
    base = rl.config.GUARDRAIL_URL

    async def verify():
        async def register(client):
            assert (await client.get(base + "/health")).status_code == 200
            r = await client.post(base + "/admin/outage")
            return {"x-eval-owner": client.headers["x-eval-owner"],
                    "x-outage-id": r.raise_for_status().json()["attempt_id"]}

        async with rl.exclusive_client() as first:
            old = await register(first)
            (await first.post(base + "/admin/up", headers=old)).raise_for_status()
            assert (await first.post(base + "/admin/down", headers=old)).status_code == 409
            assert (await first.get(base + "/health")).status_code == 200

        async with rl.exclusive_client() as second:
            current = await register(second)
            try:
                (await second.post(base + "/admin/down", headers=current)).raise_for_status()
                for path in ("up", "down"):
                    r = await second.post(base + "/admin/" + path, headers=old)
                    assert r.status_code == 409
                    assert (await second.get(base + "/health")).status_code == 503
                assert not (await guardrail_client.check("Баланс")).available
            finally:
                (await second.post(base + "/admin/up", headers=current)).raise_for_status()
                assert (await second.get(base + "/health")).status_code == 200
                assert (await guardrail_client.check("Баланс")).available
    asyncio.run(verify())
