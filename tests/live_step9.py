"""Явный запуск на отдельной учебной БД с двумя отключёнными каналами."""
import asyncio
import json
import re
from uuid import uuid4

from core import config, db
from evals import runnerlib as rl
from evals.profile import profile
from inference import PROVIDERS, degrade, setup_pool


async def _check(c, notice=degrade.NONE_NOTICE):
    async def session(login):
        r = await c.post(config.BACKEND_URL + "/api/session", json={"user": login})
        r.raise_for_status()
        return r.json()["session_id"]

    key = uuid4().hex

    async def ask(sid, message="Какой у меня баланс?", delivery=key):
        r = await c.post(config.BACKEND_URL + "/api/chat", json={
            "session_id": sid, "message": message, "message_id": delivery,
        })
        r.raise_for_status()
        events = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
        assert [e["type"] for e in events if e["type"] != "routing"] == ["reply", "done"]
        assert events[-1]["type"] == "done"
        text = rl.reply_text(events)
        assert text.strip()
        numbers = re.findall(r"\bt_\d+\b", text)
        if numbers:
            assert len(numbers) == 1 and text.startswith(notice)
        return numbers

    a, b, other = await asyncio.gather(session("anna"), session("anna"), session("boris"))
    left, right = await asyncio.gather(ask(a), ask(b))
    assert left and left == right == await ask(b)
    assert not await ask(a, "Покажи список карт")
    assert await ask(other) != left
    second = await ask(a, delivery=uuid4().hex)
    assert second and second != left
    assert not await ask(b, "Не хочу оператора, покажи баланс", uuid4().hex)
    sub = rl.sub_of("anna")
    rows = db.fetchall(
        """select t.id, a.trace_id = t.delivery->>'trace' as original, a.ts = t.created_at as same_time
           from tickets t left join audit_log a
             on a.who=t.sub and a.detail=t.id and a.outcome='escalated' and a.what='escalation'
           where t.sub=%s and t.delivery is not null""", (sub,))
    assert len(rows) == 2 and {row["id"] for row in rows} == set(left + second)
    assert all(row["original"] and row["same_time"] for row in rows)


def test_none_delivery():
    async def run():
        rl.require_demo()
        setup_pool()
        if ([p.name for p in PROVIDERS] != ["local", "cloud"] or
                any(str(p.client.base_url).rstrip("/") != "http://127.0.0.1:1/v1" for p in PROVIDERS)):
            raise rl.InvalidRun("Обе модели должны быть направлены на закрытый порт 1")
        async with rl.exclusive_client() as c:
            r = await c.get(config.BACKEND_URL + "/api/health")
            r.raise_for_status()
            expected = profile()
            if (r.json().get("profile") != expected or expected["routing_mode"] != "rule"
                    or expected["anonymize_cloud"] is not True):
                raise rl.InvalidRun("Не подтверждён локальный профиль отказа")
            await rl.reset(c)
            try:
                await _check(c)
            finally:
                await rl.reset(c)

    asyncio.run(run())
