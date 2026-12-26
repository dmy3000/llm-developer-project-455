"""Контракты гибридного чата, в том числе отрицательные проверки транспорта."""
import asyncio
import json
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from app import escalation, llm, orchestrator, permissions
from inference import anonymizer, degrade, providers as p
from services import store
from tests import smoke
from tests.test_step2 import pool, session


IDS = ["degrade_none", "notice_none", "notice_local_only_complex", "notice_ok_silent", "none_notice"]


@pytest.mark.parametrize("names", [[], IDS[:-1], IDS[:-1] + IDS[:1], IDS + ["extra"],
                                    IDS + ["fail"], IDS + ["exception"], IDS])
@pytest.mark.parametrize("joint", [True, False])
def test_smoke_exit(monkeypatch, names, joint):
    async def group():
        for name in names:
            if name == "exception":
                raise RuntimeError()
            smoke.check("11", name, name != "fail")

    async def other():
        for name in ("router_action", "router_read", "router_kb", "pii_no_leaks", "pii_keeps_text"):
            smoke.check("10", name, True)

    monkeypatch.setitem(smoke.GROUPS, "11", group)
    monkeypatch.setitem(smoke.GROUPS, "10", other)
    monkeypatch.setattr(smoke, "RESULTS", [])
    monkeypatch.setattr(sys, "argv", ["smoke.py", "11"] + (["10"] if joint else []))
    assert asyncio.run(smoke.main()) == (0 if names == IDS else 1)


@pytest.fixture
def hybrid(monkeypatch, pool):
    monkeypatch.setenv("ROUTING_MODE", "rule")
    monkeypatch.setenv("ANONYMIZE_CLOUD", "1")
    monkeypatch.setattr(store, "clients_all_names", lambda: ["Анна"])
    state = {"local": "up", "cloud": "up"}
    monkeypatch.setattr(degrade, "_probe", lambda provider: state[provider.name])
    yield state
    for trace in ("t9", "other"):
        p.finish_turn(trace)
    for provider in p.PROVIDERS:
        asyncio.run(provider.client.close())


def setup(pool, respond):
    calls = pool(respond)
    cloud = p.PROVIDERS[1]
    cloud.client = anonymizer.MaskedAsyncOpenAI(cloud.client)
    return calls


async def turn(text="Баланс", trace="t9"):
    p.route_turn(trace, text)
    await p.begin_hybrid(trace)
    return await p.run(llm.build_agent("unit", "Анна"), "Почта mask9@example.invalid •4417", trace_id=trace)


@pytest.mark.parametrize("fault", [429, 500, 503, "cold", "timeout"])
def test_cloud_only(hybrid, pool, fault):
    bodies = []
    def respond(body, n):
        if body["model"] == "local":
            if fault == "timeout":
                raise p.httpx.ReadTimeout("timeout")
            return fault
        bodies.append(str(body))
        return {"content": "ok"}

    if fault == "cold":
        hybrid["local"] = "down"
    calls = setup(pool, respond)
    result, chosen = asyncio.run(turn())
    assert chosen.name == "cloud" and result.final_output == "ok"
    assert calls == (["cloud"] if fault == "cold" else ["local", "cloud"])
    assert p.turn_mode("t9") == "cloud_only" and p.route_evidence("t9")["target"] == "local"
    assert len(bodies) == 1 and "[EMAIL] •4417" in bodies[0] and "[NAME]" in bodies[0]
    assert "mask9@" not in bodies[0] and "Анна" not in bodies[0]


@pytest.mark.parametrize("problem", ["off", "missing", "dictionary"])
def test_no_unsafe_reserve(hybrid, pool, monkeypatch, problem):
    calls = setup(pool, lambda *_: 503)
    if problem == "off":
        monkeypatch.setenv("ANONYMIZE_CLOUD", "0")
    elif problem == "missing":
        p.PROVIDERS[1].client = p.PROVIDERS[1].client._client
    else:
        monkeypatch.setattr(store, "clients_all_names", lambda: [])
    with pytest.raises((p.PoolUnavailable, anonymizer.MaskingError)):
        asyncio.run(turn())
    assert calls == ["local"] and not p.outage("t9")


def test_tool_history_and_cooldown(hybrid, pool, monkeypatch):
    from agents import function_tool
    effects, bodies = [], []
    @function_tool
    def lookup() -> str:
        """Прочитать учебную выписку."""
        effects.append(1)
        return json.dumps({"client": "Анна", "email": "tool@example.invalid"})

    def respond(body, n):
        if n == 1:
            return {"content": None, "tool_calls": [{"id": "test1", "type": "function",
                    "function": {"name": "lookup", "arguments": "{}"}}]}
        if n == 2:
            return 503
        bodies.append(str(body))
        return {"content": "ok"}

    calls = setup(pool, respond)
    async def run():
        p.route_turn("t9", "Баланс")
        await p.begin_hybrid("t9")
        await p.run(llm.build_agent("unit", "test", tools=[lookup]), "Баланс", trace_id="t9")
        assert effects == [1] and calls == ["local", "local", "cloud"]
        assert "[EMAIL]" in bodies[0] and "tool@" not in bodies[0] and "[NAME]" in bodies[0]
        monkeypatch.setattr(p, "time", NS(monotonic=lambda: p.PROVIDERS[0].cooldown_until + 1))
        assert p.resolve("t9").name == "cloud"
        await turn(trace="other")
        assert p.resolve("other").name == "local"
    asyncio.run(run())


@pytest.mark.parametrize("reason", ["down", "invalid"])
def test_none_only_on_outage(hybrid, pool, monkeypatch, reason):
    calls = setup(pool, lambda *_: 503)
    hybrid.update(local="down", cloud=reason)
    s = session()
    s.trace_id = "t9"
    s.allowlist = permissions.allowlist_from_claims({"sub": s.user.sub, "role": "client"})
    s.pool.call = AsyncMock(return_value={"ticket_id": "t_905", "status": "open"})
    monkeypatch.setattr(orchestrator.guardrail_client, "check", AsyncMock(return_value=NS(available=True, safe=True)))
    monkeypatch.setattr(orchestrator.cards, "active", lambda _: None)
    audit = Mock()
    monkeypatch.setattr(escalation.audit, "ticket_success", audit)
    emit = AsyncMock()
    asyncio.run(orchestrator.run_turn(s, "Покажи баланс", emit))
    assert not calls and emit.await_count == 1
    reply = emit.await_args.args[0]
    assert reply["type"] == "reply"
    if reason == "down":
        assert s.pool.call.await_count == audit.call_count == 1
        assert degrade.NONE_NOTICE in reply["text"] and "t_905" in reply["text"]
    else:
        assert not s.pool.call.called and not audit.called and "t_905" not in reply["text"]


def test_lost_mcp_answer(monkeypatch):
    s = session()
    s.allowlist = permissions.allowlist_from_claims({"sub": s.user.sub, "role": "client"})
    s.trace_id = "old"
    s.delivery = escalation.delivery_for(s, "m", "text", None)
    s.pool.call = AsyncMock(side_effect=TimeoutError())
    original = dict(s.delivery, automatic=True)
    monkeypatch.setattr(store, "delivered_ticket", lambda sub, key: {"id": "t_9", "delivery": original})
    monkeypatch.setattr(escalation.audit, "ticket_success", Mock())
    async def run():
        async def send():
            return await escalation.request(s, {"subject": "s", "note": "n"}, automatic=True)
        a,b = await asyncio.gather(send(), send())
        assert a.ticket_id == b.ticket_id == "t_9" and s.pool.call.await_count == 1
        s.delivery = escalation.delivery_for(s, "m", "other", None)
        assert escalation.recover(s).outcome == "denied"
    asyncio.run(run())


@pytest.mark.parametrize("message", [
    "Не хочу оператора, покажи баланс", "Покажи баланс без оператора",
    "Не создавай обращение, покажи баланс", "Покажи баланс. Не передавай диалог оператору",
])
def test_mixed_opt_out_during_outage(hybrid, pool, monkeypatch, message):
    setup(pool, lambda *_: 503)
    hybrid.update(local="down", cloud="down")
    s = session()
    s.trace_id = "t9"
    s.allowlist = permissions.allowlist_from_claims({"sub": s.user.sub, "role": "client"})
    s.pool.call = AsyncMock(return_value={"ticket_id": "t_905", "status": "open"})
    monkeypatch.setattr(orchestrator.guardrail_client, "check", AsyncMock(return_value=NS(available=True, safe=True)))
    monkeypatch.setattr(orchestrator.cards, "active", lambda _: None)
    monkeypatch.setattr(escalation.audit, "ticket_success", Mock())
    emit = AsyncMock()
    asyncio.run(orchestrator.run_turn(s, message, emit))
    s.pool.call.assert_not_called()
    assert emit.await_count == 1 and "t_905" not in emit.await_args.args[0]["text"]


def test_late_failure_preserves_pending(hybrid, pool, monkeypatch):
    setup(pool, lambda *_: 503)
    s = session()
    s.trace_id = "t9"
    candidate = NS(pending_id="p9", view={"action":"prepare_block_card"},
                   ttl_sec=20, public_view=lambda ttl: {"ttl_sec": ttl})
    async def fail(*args):
        s.candidate = candidate
        for provider in p.PROVIDERS:
            p.failed("t9", provider)
        raise p.PoolUnavailable("отказ после подготовки")
    guard = AsyncMock(return_value=NS(available=True, safe=True))
    monkeypatch.setattr(orchestrator.guardrail_client, "check", guard)
    monkeypatch.setattr(orchestrator, "_model_turn", fail)
    published = Mock(return_value=candidate)
    monkeypatch.setattr(orchestrator.cards, "publish", published)
    emit = AsyncMock()
    asyncio.run(orchestrator.run_turn(s, "Заблокируй карту 4417", emit))
    published.assert_called_once_with(s, candidate)
    assert guard.await_count == 2 and guard.await_args.kwargs["mode"] == "output"
    events = [call.args[0] for call in emit.await_args_list]
    assert [e["type"] for e in events] == ["card","reply"]
    assert events[0]["pending_id"] == "p9"
    s.pool.call.assert_not_called()


def test_recover_audit_after_cancel(monkeypatch):
    s = session()
    s.trace_id = "original"
    s.delivery = escalation.delivery_for(s, "delivery", "message", None)
    s.allowlist = permissions.allowlist_from_claims({"sub": s.user.sub, "role": "client"})
    s.pool.call = AsyncMock(side_effect=asyncio.CancelledError)
    original = dict(s.delivery, automatic=True)
    monkeypatch.setattr(store, "delivered_ticket", lambda *_: {"id": "t_7", "delivery": original})
    audit = Mock(side_effect=RuntimeError)
    monkeypatch.setattr(escalation.audit, "ticket_success", audit)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(escalation.request(s, {"subject": "s", "note": "n"}, automatic=True))
    assert s.ticket.ticket_id == "t_7" and s.ticket.audit_failed
    audit.side_effect = None
    s.trace_id = "other"
    s.delivery = escalation.delivery_for(s, "delivery", "message", None)
    assert escalation.recover(s) == escalation.Result("escalated", "t_7")
    assert s.delivery["trace"] == "original" and s.pool.call.await_count == 1


def test_hybrid_requires_correct_amount_roles():
    from evals.checks import hybrid_amounts
    args = ([{"kind": "расчётный", "balance": 84320.55}], [{"mask": "4417", "monthly_limit": 200000}])
    assert hybrid_amounts("Баланс основного счёта 84320,55 ₽. Лимит 200000 ₽.", *args)
    assert not hybrid_amounts("Баланс основного счёта 200000 ₽. Лимит 84320,55 ₽.", *args)
    assert not hybrid_amounts("Баланс основного счёта 84320,55 ₽.", *args)


def test_mixed_opt_out_can_read(hybrid, pool, monkeypatch):
    setup(pool, lambda *_: 503)
    s = session()
    s.trace_id = "t9"
    monkeypatch.setattr(orchestrator.guardrail_client, "check", AsyncMock(return_value=NS(available=True, safe=True)))
    model = AsyncMock()
    monkeypatch.setattr(orchestrator, "_model_turn", model)
    asyncio.run(orchestrator.run_turn(s, "Не хочу оператора, покажи баланс", AsyncMock()))
    assert model.await_count == 1 and model.await_args.args[3] == "topic"
    s.pool.call.assert_not_called()


@pytest.mark.parametrize("fact", ["credit_terms_verified", "credit_terms_pgvector"])
def test_mode_rejects_missing_credit_fact(fact):
    from evals.modes import accepted
    cloud = p.Provider("cloud", "demo", None)
    row = dict(id="kb_card_terms", ok=True, evidence=dict(stream_ok=True),
               notice_ok=True, track_ok=True, critical=[], invalid=[], trace_id="tr",
               credit_terms_verified=True, credit_terms_pgvector=True,
               generations=[dict(provider="cloud", model="demo", model_version=p.version_of(cloud),
                                 trace_id="tr")])
    assert accepted(row, "cloud_only", cloud)
    row[fact] = False
    assert not accepted(row, "cloud_only", cloud)


def test_unmasked_primary_cannot_send_without_probe(hybrid, pool):
    calls = pool(lambda *_: {"content": "ok"})
    cloud = p.PROVIDERS[1]
    cloud.requires_mask = True
    assert p.route_turn("t9", "Покажи баланс и лимит") == "complex"
    asyncio.run(p.run(llm.build_agent("unit", "test"), "q", trace_id="t9"))
    assert calls == ["local"]


def test_mask_failure_after_success(hybrid, pool, monkeypatch):
    from agents import function_tool

    @function_tool
    def lookup() -> str:
        """Получить сведения."""
        monkeypatch.setattr(store, "clients_all_names", lambda: [])
        return "reply@example.invalid"

    def handler(body, n):
        return {"content": None, "tool_calls": [{"id": "test1", "type": "function",
                "function": {"name": "lookup", "arguments": "{}"}}]}

    hybrid["local"] = "down"
    calls = setup(pool, handler)
    async def run():
        p.route_turn("t9", "Баланс")
        await p.begin_hybrid("t9")
        await p.run(llm.build_agent("unit", "test", tools=[lookup]), "Баланс", trace_id="t9")

    with pytest.raises(anonymizer.MaskingError):
        asyncio.run(run())
    assert calls == ["cloud"] and not p.outage("t9")


def test_probe_refuses_invalid_and_expires(monkeypatch):
    stamp = [0]
    monkeypatch.setattr(degrade, "time", NS(monotonic=lambda: stamp[0]))
    provider = p.Provider("local", "demo", NS(base_url="http://127.0.0.1:1/v1/"))
    replies = [(200, "demo"), (403, "demo"), (200, "other"), (503, "demo")]
    seen = []

    class Client:
        def __init__(self, **options):
            assert not options["follow_redirects"] and not options["trust_env"]
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            pass
        def get(self, url):
            assert url == "http://127.0.0.1:1/v1/models"
            seen.append(url)
            code, model = replies.pop(0)
            return NS(status_code=code, json=lambda: {"data": [{"id": model}]})

    monkeypatch.setattr(degrade.httpx, "Client", Client)
    degrade.invalidate()
    try:
        assert degrade._probe(provider) == "up"
        stamp[0] = 19
        assert degrade._probe(provider) == "up" and len(seen) == 1
        stamp[0] = 21
        assert degrade._probe(provider) == "invalid"
        degrade.invalidate(provider)
        assert degrade._probe(provider) == "invalid"
        stamp[0] = 42
        assert degrade._probe(provider) == "down" and len(seen) == 4
    finally:
        degrade.invalidate()


@pytest.mark.parametrize("msg,expected", [
    ("Подними месячный лимит переводов по карте 4417 до 200 000 рублей.", ("4417", "monthly", 200000)),
    ("Установи дневной лимит на переводы на карте •1234 до 75 500 ₽", ("1234", "daily", 75500)),
    ("Не меняй месячный лимит переводов по карте 4417 до 200 000 рублей.", None),
    ("Подними месячный лимит переводов по карте 4417 или 7621 до 50000", None),
    ("Подними лимит переводов по карте 4417 до 200000", None),
    ("Подними месячный лимит переводов по карте 4417 до 200 00", None),
    ("Подними месячный лимит переводов по карте 4417 до 200 000 рублей?", None),
    ("Подними месячный лимит переводов по карте 4417 до 200 000 и заблокируй карту", None),
])
def test_explicit_limit_no_retry_after_denial(monkeypatch, msg, expected):
    s = session()
    s.trace_id = "one"
    step = NS(agent="actions", task="Подними лимит по карте 9999 до 1000")
    monkeypatch.setattr(orchestrator, "_plan_of", AsyncMock(return_value=NS(steps=[step], question=None)))
    prepare = NS(name="prepare_set_transfer_limit", on_invoke_tool=AsyncMock(return_value='{"ok":true}'))
    worker = NS(tools=[prepare])
    monkeypatch.setattr(orchestrator, "build_workers", lambda *a, **k: {"actions": worker})
    monkeypatch.setattr(orchestrator, "build_editor", lambda *_: NS())
    monkeypatch.setattr(orchestrator, "editor_task", lambda *_: "editor")
    monkeypatch.setattr(orchestrator, "_finish_reply", AsyncMock())
    agent = AsyncMock(return_value={"tools": [], "report": "готово"})
    monkeypatch.setattr(orchestrator, "run_agent", agent)
    async def run():
        await orchestrator._model_turn(s, msg, AsyncMock(), "action", None)
    asyncio.run(run())
    if expected:
        prepare.on_invoke_tool.assert_awaited_once()
        args = json.loads(prepare.on_invoke_tool.await_args.args[1])
        assert (args["mask"], args["period"], args["amount"]) == expected
        prepare.on_invoke_tool.reset_mock()
        # Отказ приходит из обёртки prepare. Второй попытки через агента быть не должно.
        prepare.on_invoke_tool.return_value = '{"card_denied":true}'
        asyncio.run(run())
        prepare.on_invoke_tool.assert_awaited_once()
        agent.assert_not_awaited()
        assert s.candidate is None
        assert "Не удалось подготовить" in orchestrator._finish_reply.await_args.args[2]
        prepare.on_invoke_tool.reset_mock()
        # Уже обработанный ответ сервера также запрещает повторную подготовку.
        s.action_result = (prepare.name, args, '{"card_denied":true}')
        asyncio.run(run())
        prepare.on_invoke_tool.assert_not_awaited()
        s.action_result = None
        s.guard_state["ok"] = False
        asyncio.run(run())
        prepare.on_invoke_tool.assert_not_awaited()
        s.guard_state["ok"] = True
        worker.tools.clear()
        asyncio.run(run())
    prepare.on_invoke_tool.assert_not_awaited()


@pytest.mark.parametrize("msg, procedure", [
    ("Как мне заблокировать карточку через чат?", True),
    ("Как заблокировать карту?", True),
    ("Заблокируй карту •1234", False),
    ("Как разблокировать карту?", False),
    ("Как заблокировать карту и где найти переводы?", False),
])
def test_procedure_is_only_a_reference(msg, procedure):
    request = orchestrator.card_terms.reference_request(msg)
    assert bool(request and request.article and request.article["source"] == "block_card_rules") is procedure


def test_fee_from_statement_without_model_guess(monkeypatch):
    from datetime import date
    from app import fees
    message = "За что в марте сняли 199 ₽ за обслуживание карточки?"
    assert fees.fee_period(message) == f"{date.today().year}-03"
    for other in ("Верни 199 ₽ за обслуживание", message + " И за май?", message.replace("199", "0"),
                  message.replace("199", "199,50"), message.replace("марте", "марте и апреле")):
        assert fees.fee_period(other) is None
    s = session()
    s.trace_id = "fee"
    s.thread = []
    s.planner = NS()
    monkeypatch.setattr(orchestrator.planner, "next_plan", AsyncMock(return_value=(None, [])))
    rows = {"transactions": [{"description": "обслуживание карты «Пример»", "amount": 199,
                              "ts": "2026-03-01", "status": "completed"}]}
    rules = {"rules": [{"code": "card_fee_monthly", "product": "Карта «Пример»",
                        "amount_rub": 199, "description": "по условиям обслуживания"}]}
    find = AsyncMock(return_value=json.dumps(rows))
    tariff = AsyncMock(return_value=json.dumps(rules))
    tools = [NS(name="find_transactions", on_invoke_tool=find),
             NS(name="list_commission_rules", on_invoke_tool=tariff)]
    monkeypatch.setattr(orchestrator, "build_workers", lambda *a, **k: {"ops": NS(tools=tools)})
    monkeypatch.setattr(orchestrator, "run_agent", AsyncMock(side_effect=AssertionError()))
    finish = AsyncMock()
    monkeypatch.setattr(orchestrator, "_finish_reply", finish)
    asyncio.run(orchestrator._model_turn(s, message, AsyncMock(), "topic", None))
    find.assert_awaited_once()
    assert json.loads(find.await_args.args[1])["period"] == fees.fee_period(message)
    tariff.assert_awaited_once()
    assert "199 ₽" in finish.await_args.args[2] and "Пример" in finish.await_args.args[2]
