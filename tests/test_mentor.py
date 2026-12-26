"""Проверки замечаний ревью без доступа к сети и к банковской БД."""
import asyncio
import json
from datetime import date
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from app import escalation, fees, llm, orchestrator, permissions
from inference import anonymizer as a, degrade, providers as p
from services import store
from tests.test_step2 import pool, session
from tests.test_step8 import wire
from tests.test_step9 import hybrid, setup, turn

QUESTION = "Покажи баланс Бориса и какой лимит у Анны?"
SAFE = "Покажи баланс [NAME] и какой лимит у [NAME]?"
PII = {
    "mentor": (QUESTION, SAFE),
    "genitive": ("Нет Анны и Бориса", "Нет [NAME] и [NAME]"),
    "dative": ("Анне, БОРИСУ", "[NAME], [NAME]"),
    "accusative": ("Анну и Бориса!", "[NAME] и [NAME]!"),
    "instrumental": ("С Анной, Анною и Борисом.", "С [NAME], [NAME] и [NAME]."),
    "prepositional": ("Об Анне и Борисе", "Об [NAME] и [NAME]"),
    "full": ("Соколовой Анне Петровне, Анне", "[NAME], [NAME]"),
    "keep": ("Борисов и ванна, •4417, 75000 ₽, Лимит, 2026-09",)*2,
}


@pytest.mark.parametrize("key", PII)
def test_declensions(key):
    source, expected = PII[key]
    assert a.mask_text(source, names=["Анна", "Борис"]) == expected


@pytest.mark.parametrize("order", ["cloud", "local,cloud"])
@pytest.mark.parametrize("mode", ["off", "rule", "prompt"])
@pytest.mark.parametrize("enabled", [True, False])
def test_bank_boundary(wire, monkeypatch, order, mode, enabled):
    monkeypatch.setenv("LLM_PROVIDER_ORDER", order)
    monkeypatch.setenv("ROUTING_MODE", mode)
    monkeypatch.setenv("ANONYMIZE_CLOUD", str(int(enabled)))
    monkeypatch.setattr(store, "clients_all_names", lambda: ["Анна", "Борис"])
    monkeypatch.setattr(degrade, "_probe", lambda _: "up")
    monkeypatch.setattr(p.router, "classify_with_model", AsyncMock(return_value="simple_read"))
    p.setup_pool()

    async def send():
        await p.route_turn_async("privacy", "Баланс")
        await p.begin_hybrid("privacy")
        await p.run(llm.build_agent("unit", "demo"), QUESTION, trace_id="privacy")

    try:
        if enabled:
            asyncio.run(send())
            assert wire[-1]["model"] == "cloud"
            assert wire[-1]["messages"][-1]["content"] == SAFE
        else:
            with pytest.raises((a.MaskingError, p.PoolUnavailable)):
                asyncio.run(send())
            assert not p.outage("privacy")
            assert all(body["model"] != "cloud" for body in wire)
    finally:
        p.finish_turn("privacy")


def test_nested_names():
    data = {"client": "Борису", "history": ["Анны"]}
    nested = json.dumps(data)
    msg = [{"role": "user", "content": QUESTION},
           {"role": "assistant", "tool_calls": [{"type": "function", "id": "test",
            "function": {"name": "lookup", "arguments": nested}}]},
           {"role": "tool", "content": json.dumps({"result": nested}), "tool_call_id": "test"}]
    masked = a.mask_messages(msg, names=["Анна", "Борис"])
    assert msg[0]["content"] == QUESTION and masked[0]["content"] == SAFE
    expected = {"client": "[NAME]", "history": ["[NAME]"]}
    assert json.loads(masked[1]["tool_calls"][0]["function"]["arguments"]) == expected
    assert json.loads(json.loads(masked[2]["content"])["result"]) == expected


@pytest.mark.parametrize("order", ["local", "cloud", "local,cloud"])
@pytest.mark.parametrize("fault", ["down", "invalid", "generation", "cooldown"])
def test_off_outage(hybrid, pool, monkeypatch, order, fault):
    monkeypatch.setenv("ROUTING_MODE", "off")
    calls = setup(pool, lambda *_: 503)
    p.PROVIDERS[:] = [v for v in p.PROVIDERS if v.name in order.split(",")]
    for v in p.PROVIDERS:
        hybrid[v.name] = fault if fault in ("down", "invalid") else "up"
        if fault == "cooldown":
            v.cool_down()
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
    assert calls == (order.split(",") if fault == "generation" else [])
    assert emit.await_count == 1 and emit.await_args.args[0]["type"] == "reply"
    text = emit.await_args.args[0]["text"]
    assert s.pool.call.await_count == audit.call_count == int(fault != "invalid")
    assert ("t_905" in text) == (fault != "invalid")
    if "," not in order:
        assert "обе" not in text
    p.finish_turn("t9")
    assert not p.outage("t9")


@pytest.mark.parametrize("msg, month", [
    ("Почему в сентябре с меня списали 590 рублей за обслуживание карты?", 9),
    ("За что с меня сняли в марте 199 ₽ за обслуживание карточки?", 3),
    ("Почему удержали 300 рублей за обслуживание карты в мае?", 5),
    ("Почему в июне и июле списали 300 рублей за обслуживание карты?", None),
    ("Почему в мае не списали 300 рублей за обслуживание карты?", None),
    ("Верни 590 рублей за обслуживание карты в сентябре", None),
])
def test_period(monkeypatch, msg, month):
    monkeypatch.setattr(fees, "date", NS(today=lambda: date(2026, 12, 1)))
    assert fees.fee_period(msg) == (f"2026-{month:02d}" if month else None)


def test_ambiguous_fee():
    assert fees.ambiguous_fee("Почему в мае и в июне списали 300 ₽ за обслуживание карты?")
    assert not fees.ambiguous_fee("Почему в июне списали 300 ₽ за обслуживание карты?")


@pytest.mark.parametrize("evaluation", [True, False])
def test_failed_generation_keeps_error_and_only_reports_actual_route(monkeypatch, evaluation):
    from app import main, sessions
    from tests.test_step2 import send, receive
    s = session()
    monkeypatch.setattr(sessions, "SESSIONS", {s.session_id: s})
    monkeypatch.setattr(main, "_eval_request", lambda request: evaluation)
    monkeypatch.setenv("ROUTING_MODE", "rule")

    async def fail(current, message, emit):
        await p.route_turn_async(current.trace_id, message)
        raise ValueError("invalid_receipt")

    monkeypatch.setattr(orchestrator, "run_turn", fail)

    async def run():
        return await receive(await send(s, "Подними месячный лимит переводов"))

    events = asyncio.run(run())
    assert [e["type"] for e in events] == (["error", "routing", "done"] if evaluation else ["error", "done"])
    assert "invalid_receipt" not in str(events)
    if evaluation:
        assert events[1]["decision"]["trace_id"] == events[0]["trace_id"]


@pytest.mark.parametrize("message, expected", [
    ("Заблокируй карту •1234!", ("prepare_block_card", {"mask": "1234"})),
    ("Подними месячный лимит переводов по карте 4417 до 200 000 рублей.",
     ("prepare_set_transfer_limit", dict(mask="4417", period="monthly", amount=200000))),
    ("Заблокируй карту", None),
    ("Заблокируй карту 1234 и 4321", None),
    ("Заблокируй карту 1234 без подтверждения", None),
    ("Не блокируй карту 1234", None),
    ("Как заблокировать карту 1234?", None),
    ("Увеличь месячный лимит переводов по карте 4417 до 20 00", None),
])
def test_explicit_action(message, expected):
    assert orchestrator.explicit_action(message) == expected


@pytest.mark.parametrize("message,name,args", [
    ("Заблокируй карту 4417", "prepare_block_card", {"mask": "4417"}),
    ("Подними месячный лимит переводов по карте 4417 до 200 000 рублей.",
     "prepare_set_transfer_limit", dict(mask="4417", period="monthly", amount=200000)),
])
@pytest.mark.parametrize("allowed", [False, True])
def test_prepare_once_without_second_generation(monkeypatch, message, name, args, allowed):
    s = NS(guard_state={"ok": True}, ticket=None, candidate=None, action_result=None)
    card = NS(pending_id="one")
    async def invoke(ctx, raw):
        assert json.loads(raw) == args
        if allowed:
            s.candidate = card
        return json.dumps({"ok": allowed})
    tool = NS(name=name, on_invoke_tool=AsyncMock(side_effect=invoke))
    plan = NS(steps=[NS(agent="actions")], question=None)
    monkeypatch.setattr(orchestrator, "_plan_of", AsyncMock(return_value=plan))
    monkeypatch.setattr(orchestrator, "build_workers", lambda *a, **k: {"actions": NS(tools=[tool])})
    generation = AsyncMock(side_effect=ValueError("лишний вызов модели"))
    monkeypatch.setattr(orchestrator, "run_agent", generation)
    finish = AsyncMock()
    monkeypatch.setattr(orchestrator, "_finish_reply", finish)
    asyncio.run(orchestrator._model_turn(s, message, AsyncMock(), "action", None))
    tool.on_invoke_tool.assert_awaited_once()
    generation.assert_not_awaited()
    finish.assert_awaited_once()
    assert (s.candidate is card) == allowed
    assert bool(finish.await_args.args[2]) != allowed


def test_wrong_answers_do_not_pass():
    from scripts.mentor_review import cases, facts
    by_id = {row["id"]: row for row in cases()}
    limit = by_id["monthly"]
    call = dict(tool="get_card_limits", outcome="ok", args={"mask": "4417"})
    answer = f"Месячный лимит •4417 — {limit['amount']} ₽"
    assert facts(limit, answer, [], [call])
    assert not facts(dict(limit, amount=999), answer, [], [call])
    assert not facts(limit, answer, [], [dict(call, args={"mask": "7621"})])
    assert not facts(limit, answer, [], [dict(call, outcome="tool_error")])
    assert not facts(limit, "Месячный лимит •4417 неизвестен", [], [call])
    article = by_id["autopay"]
    hit = dict(tool="search_kb", outcome="ok", args={"query": "после блокировки"})
    text = "После блокировки автоматические платежи и подписки перестают проходить."
    assert facts(article, text, ["block_card_rules"], [hit])
    assert not facts(article, text, [], [hit])
    assert not facts(article, text.replace("перестают", "продолжат"), ["block_card_rules"], [hit])
    assert not facts(article, text.replace("перестают", "не перестают"), ["block_card_rules"], [hit])
    assert not facts(by_id["statement"], "590 ₽, Всё про, обслуживание, 75 000 ₽", [], [])


def test_mandatory_controls(monkeypatch):
    import hashlib
    from pathlib import Path
    from scripts import mentor_review as review
    inputs = review.cases()
    rows = []
    for mode in review.MODES:
        for case in inputs:
            agent = case["agent"]
            live = mode == "live"
            raw = [agent] if live else [] if mode == "empty" else [review.WRONG[agent]]
            tools = case["tool"]
            rows.append(dict(mode=mode, id=case["id"], trace=mode + case["id"], ok=live,
                             raw=raw, applied=raw, facts=live,
                             tools=(tools if isinstance(tools, list) else [tools]) if live else []))
    src = review.battery.source_version()
    model = {"name": "local", "model": "q"}
    report = dict(source=src, revision=review.git_rev(), profile=dict(providers=[model],
                  source_version=src, routing_mode="rule"),
                  cases=hashlib.sha256(review.CASES.read_bytes()).hexdigest(),
                  checker=hashlib.sha256(Path(review.__file__).read_bytes()).hexdigest(),
                  pii=review.pii_check.verified(live=False), battery=review.battery.battery_version(),
                  basic={s["id"]: dict(ok=True, plan=[]) for s in review.battery.load_scenarios()},
                  variant=dict(next(r for r in rows if r["id"] == "monthly"), trace="extra"),
                  results=rows)
    review.verify(report)
    monkeypatch.setattr(review.gate, "check_thresholds", lambda *a, **k: {"verdict": "pass"})
    for bad in [{}, dict(report, source="stale"), dict(report, results=rows[:-1]),
                dict(report, results=[dict(rows[0], ok=False), *rows[1:]]),
                dict(report, results=[dict(rows[0], tools=[]), *rows[1:]]),
                dict(report, results=[*rows[:-1], rows[0]]),
                dict(report, results=[*rows[:-1], dict(rows[-1], facts=True)])]:
        with pytest.raises(review.rl.InvalidRun):
            review.verify_with_gate(bad, "green")


@pytest.mark.parametrize("name", ["local", "cloud"])
def test_single_channel_healthy(hybrid, pool, monkeypatch, name):
    monkeypatch.setenv("ROUTING_MODE", "off")
    calls = setup(pool, lambda *_: {"content": "ok"})
    p.PROVIDERS[:] = [v for v in p.PROVIDERS if v.name == name]
    asyncio.run(turn())
    assert calls == [name] and p.turn_mode("t9") == "ok" and not p.outage("t9")


def test_mask_disabled_during_generation(wire, monkeypatch):
    monkeypatch.setenv("ANONYMIZE_CLOUD", "1")
    monkeypatch.setenv("LLM_PROVIDER_ORDER", "cloud")
    p.setup_pool()
    def dictionary():
        monkeypatch.setenv("ANONYMIZE_CLOUD", "0")
        return ["Анна", "Борис"]
    monkeypatch.setattr(store, "clients_all_names", dictionary)
    with pytest.raises(a.MaskingError):
        asyncio.run(p.run(llm.build_agent("unit", "test"), QUESTION, trace_id="off_now"))
    assert not wire
    p.finish_turn("off_now")


def test_audit_recovery_after_delivery(monkeypatch):
    s = session()
    s.trace_id = "original"
    s.allowlist = permissions.allowlist_from_claims({"sub": s.user.sub, "role": "client"})
    s.delivery = escalation.delivery_for(s, "request", "text", None)
    delivery = dict(s.delivery, automatic=True)
    s.pool.call = AsyncMock(return_value={"ticket_id": "t_905", "status": "open"})
    audit = Mock(side_effect=[OSError(), None])
    monkeypatch.setattr(escalation.audit, "ticket_success", audit)
    monkeypatch.setattr(store, "delivered_ticket", lambda sub, key: {"id": "t_905", "delivery": delivery})
    first = asyncio.run(escalation.request(s, {"subject": "s", "note": "n"}, automatic=True))
    assert first.audit_failed
    s.trace_id = "new"
    s.delivery = escalation.delivery_for(s, "request", "text", None)
    recovered = escalation.recover(s)
    assert recovered.ticket_id == first.ticket_id and not recovered.audit_failed
    assert s.delivery["trace"] == "original" and audit.call_count == 2 and s.pool.call.await_count == 1


@pytest.mark.parametrize("reason", ["invalid", "unsafe", "down"])
def test_mixed_unavailability(hybrid, pool, monkeypatch, reason):
    monkeypatch.setenv("ROUTING_MODE", "off")
    calls = setup(pool, lambda *_: 503)
    hybrid.update(local="down", cloud=reason)
    if reason == "unsafe":
        monkeypatch.setenv("ANONYMIZE_CLOUD", "0")
    with pytest.raises(p.PoolUnavailable):
        asyncio.run(turn())
    assert not calls and p.outage("t9") == (reason == "down")
